"""GitHub access, host side only. Nothing here ever hands a token to a container.

Default mode: the logged-in `gh` CLI posts commit statuses (and, if a repo turns it on, one PR summary comment).
App mode (optional, off unless [github_app] is configured): a GitHub App installation token posts check runs
through the Checks API. The App's private key is only ever *named* by path; the bot passes that path to
`openssl dgst -sign` and never reads, logs, copies or prints the file.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request

from . import redact as R
from .config import Host, RepoCfg, AppCfg
from .util import sh, trim

SUMMARY_MARKER = "<!-- noosforge-ci:summary -->"
WRITE_PERMS = ("admin", "maintain", "write")
TRUSTED_ASSOCIATIONS = ("OWNER", "MEMBER")


class Unknown(RuntimeError):
    """A GitHub lookup failed: the answer is not known (retry next poll; never trusted, never a refusal)."""


KNOWN_PERMS = ("admin", "maintain", "write", "triage", "read", "none")
PERM_TTL = 300


def host_env(cfg: Host):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "XDG_CONFIG_HOME", "USER", "LANG", "GH_CONFIG_DIR", "GH_HOST")}
    env["TMPDIR"] = cfg.tmpdir
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


class GitHub:
    """Reads (open PRs, branch head, collaborator permission) and the default-mode writes, all through `gh api`."""
    def __init__(self, cfg: Host, repo: RepoCfg):
        self.cfg, self.repo = cfg, repo

    def api(self, *args, check=True):
        return sh([*self.cfg.gh, "api", *args], env=host_env(self.cfg), timeout=120, check=check).stdout

    def open_prs(self):
        out = self.api(f"repos/{self.repo.name}/pulls?state=open&per_page=100", "--paginate",
                       "--jq", '.[] | {number: .number, sha: .head.sha, draft: .draft, repo: .head.repo.full_name, assoc: .author_association, login: .user.login}')
        return [json.loads(l) for l in out.splitlines() if l.strip()]

    def branch_head(self):
        return self.api(f"repos/{self.repo.name}/branches/{self.repo.default_branch}", "--jq", ".commit.sha").strip()

    def pr_head(self, number):
        return self.api(f"repos/{self.repo.name}/pulls/{number}", "--jq", ".head.sha").strip()

    def permission(self, login):
        """Collaborator permission. Any failure (gh exit, rate limit, 5xx, unparsable reply) raises Unknown:
        the caller must treat that as 'not known', never as trusted and never as refused."""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*(\[bot\])?", login or ""):
            return "none"
        try:
            r = self.api(f"repos/{self.repo.name}/collaborators/{login}/permission", "--jq", ".permission").strip()
        except Exception as e:
            raise Unknown(f"permission lookup for {login} failed: {trim(R.redact(str(e)), 120)}")
        if r not in KNOWN_PERMS:
            raise Unknown(f"permission lookup for {login} gave an unparsable reply")
        return r

    def pr_info(self, number):
        """Fresh view of one PR for the re-check before a job runs. Raises Unknown on any API problem."""
        try:
            out = self.api(f"repos/{self.repo.name}/pulls/{int(number)}", "--jq",
                           '{state: .state, sha: .head.sha, repo: .head.repo.full_name, base: .base.repo.full_name, assoc: .author_association, login: .user.login}')
            info = json.loads(out)
        except Exception as e:
            raise Unknown(f"cannot re-read PR #{number}: {trim(R.redact(str(e)), 120)}")
        if not isinstance(info, dict) or "sha" not in info:
            raise Unknown(f"cannot re-read PR #{number}: unparsable reply")
        return info

    def whoami(self):
        return self.api("user", "--jq", ".login").strip()

    # --- default mode writes
    def post_status(self, sha, context, state, description):
        self.api("-X", "POST", f"repos/{self.repo.name}/statuses/{sha}",
                 "-f", f"state={state}", "-f", f"context={context}", "-f", f"description={trim(R.redact(description))}")

    def find_summary_comment(self, number, login):
        out = self.api(f"repos/{self.repo.name}/issues/{number}/comments?per_page=100", "--paginate", "--jq",
                       '.[] | select(.body | startswith("' + SUMMARY_MARKER + '")) | {id: .id, login: .user.login}')
        for l in out.splitlines():
            if l.strip():
                row = json.loads(l)
                if row.get("login") == login:
                    return row["id"]
        return None

    def create_comment(self, number, body):
        out = self.api("-X", "POST", f"repos/{self.repo.name}/issues/{number}/comments", "-f", f"body={body}", "--jq", ".id")
        return int(out.strip())

    def update_comment(self, comment_id, body):
        self.api("-X", "PATCH", f"repos/{self.repo.name}/issues/comments/{int(comment_id)}", "-f", f"body={body}")


# ------------------------------------------------------------------ trust

def trusted(gh, repo: RepoCfg, pr: dict, cache: dict | None = None, clock=time.monotonic, fresh=False):
    """(ok, why). ok is True, False, or None when a lookup failed (unknown: skip, post nothing, retry later).
    Only branches of this very repository, by an author with write access. Fork PRs are never run.
    A collaborator's permission is cached for at most PERM_TTL seconds, errors are never cached, and fresh=True
    skips the cache."""
    head = (pr.get("repo") or "")
    if head.lower() != repo.name.lower():
        return False, "fork or unknown head repository"
    login, assoc = pr.get("login"), pr.get("assoc")
    if assoc in TRUSTED_ASSOCIATIONS or login in repo.allow_authors:
        return True, ""
    if assoc == "COLLABORATOR":
        cache = cache if cache is not None else {}
        hit = cache.get(login)
        if fresh or not hit or clock() - hit[1] >= PERM_TTL:
            try:
                perm = gh.permission(login)
            except Unknown as e:
                cache.pop(login, None)
                return None, str(e)
            cache[login] = (perm, clock())
        else:
            perm = hit[0]
        if perm in WRITE_PERMS:
            return True, ""
        return False, f"collaborator without write access ({perm})"
    return False, f"author association {assoc or 'unknown'} has no write access"


# ------------------------------------------------------------------ comment text

def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_./-]", "", str(s).replace("@", ""))[:60]


def summary_body(sha: str, rows) -> str:
    """rows: [(job, result, seconds|None, log_id)]. No @-mentions, no log text."""
    lines = [SUMMARY_MARKER, "### noosforge-ci", "", f"Commit `{_safe(sha)[:12]}`", "",
             "| Job | Result | Duration | Log id |", "| --- | --- | --- | --- |"]
    for job, result, secs, log_id in rows:
        lines.append(f"| {_safe(job)} | {_safe(result)} | {'-' if secs is None else f'{int(secs)}s'} | `{_safe(log_id)}` |")
    lines += ["", "_Checked on a self-hosted machine. Logs stay there; nothing is deployed by this check._"]
    return "\n".join(lines)


# ------------------------------------------------------------------ reporters

class StatusReporter:
    """Default mode: commit statuses via gh."""
    mode = "statuses"

    def __init__(self, gh: GitHub):
        self.gh = gh

    def status(self, sha, context, state, desc, *, job=None, seconds=None, log_id=None):
        self.gh.post_status(sha, context, state, desc)

    def whoami(self):
        return self.gh.whoami()

    def comment_ops(self):
        return self.gh


class AppAuth:
    def __init__(self, app: AppCfg, transport=None, signer=None, clock=time.time):
        self.app, self.clock = app, clock
        self.transport = transport or self._urllib
        self.signer = signer or self._openssl_sign
        self._tokens: dict = {}

    @staticmethod
    def _b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    def _openssl_sign(self, data: bytes) -> bytes:
        # The key file is read by openssl only. This process never opens it.
        r = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(self.app.private_key_file)], input=data,
                           capture_output=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError("openssl could not sign the App JWT (is the private key file readable and valid?)")
        return r.stdout

    def jwt(self) -> str:
        t = int(self.clock())
        head = self._b64(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
        body = self._b64(json.dumps({"iat": t - 60, "exp": t + 540, "iss": str(self.app.app_id)}, separators=(",", ":")).encode())
        sig = self.signer(f"{head}.{body}".encode())
        token = f"{head}.{body}.{self._b64(sig)}"
        R.add_literal(token)
        return token

    @staticmethod
    def _urllib(method, url, headers, body):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def call(self, method, path, token, body=None):
        headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "noosforge-ci"}
        data = None
        if body is not None:
            data = json.dumps(body).encode(); headers["Content-Type"] = "application/json"
        status, raw = self.transport(method, self.app.api_url + path, headers, data)
        if status >= 300:
            raise RuntimeError(f"GitHub API {method} {path} -> {status}: {trim(R.redact(raw.decode('utf-8', 'replace')), 160)}")
        return json.loads(raw) if raw else {}

    def installation_token(self, repo: str) -> str:
        cached = self._tokens.get(repo)
        if cached and cached[1] - 120 > self.clock():
            return cached[0]
        j = self.jwt()
        inst = self.call("GET", f"/repos/{repo}/installation", j)
        tok = self.call("POST", f"/app/installations/{int(inst['id'])}/access_tokens", j, {"repositories": [repo.split('/')[1]]})
        R.add_literal(tok["token"])
        self._tokens[repo] = (tok["token"], self.clock() + 3000)
        return tok["token"]

    def api(self, repo, method, path, body=None):
        return self.call(method, path, self.installation_token(repo), body)


class AppReporter:
    """App mode: check runs (with a summary) through the Checks API. Statuses are not posted in this mode."""
    mode = "app"

    def __init__(self, auth: AppAuth, gh: GitHub, repo: RepoCfg, state):
        self.auth, self.gh, self.repo, self.state = auth, gh, repo, state

    def _output(self, state, desc, job, seconds, log_id):
        title = trim(R.redact(desc), 120)
        summary = "\n".join([f"**Job:** {_safe(job or '-')}", f"**Result:** {_safe(state)}",
                             f"**Duration:** {'-' if seconds is None else str(int(seconds)) + 's'}",
                             f"**Log id:** `{_safe(log_id or '-')}`", "",
                             "Logs stay on the self-hosted machine and are not posted here."])
        return {"title": title or state, "summary": summary}

    def status(self, sha, context, state, desc, *, job=None, seconds=None, log_id=None):
        key = f"{sha}|{context}"
        out = self._output(state, desc, job, seconds, log_id)
        name = f"{context}"
        base = f"/repos/{self.repo.name}/check-runs"
        cid = self.state.data["checkruns"].get(key) if self.state else None
        if state == "pending":
            res = self.auth.api(self.repo.name, "POST", base, {"name": name, "head_sha": sha, "status": "in_progress", "output": out})
            if self.state:
                self.state.set_map("checkruns", key, res.get("id"))
            return
        conclusion = "success" if state == "success" else "failure"
        body = {"status": "completed", "conclusion": conclusion, "output": out}
        if cid:
            self.auth.api(self.repo.name, "PATCH", f"{base}/{int(cid)}", body)
        else:
            self.auth.api(self.repo.name, "POST", base, {"name": name, "head_sha": sha, **body})

    def whoami(self):
        raise RuntimeError("not used in App mode")      # comments are matched by the id kept in state

    def comment_ops(self):
        return _AppComments(self.auth, self.repo)


class _AppComments:
    def __init__(self, auth, repo):
        self.auth, self.repo = auth, repo

    def find_summary_comment(self, number, login):
        return None

    def create_comment(self, number, body):
        return int(self.auth.api(self.repo.name, "POST", f"/repos/{self.repo.name}/issues/{int(number)}/comments", {"body": body})["id"])

    def update_comment(self, comment_id, body):
        self.auth.api(self.repo.name, "PATCH", f"/repos/{self.repo.name}/issues/comments/{int(comment_id)}", {"body": body})
