"""Shared test fixtures: a fake `gh` and a stub `docker` on PATH, and throw-away git origins.

Everything here is local and synthetic: no network, no real GitHub, no real Docker.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from noosforge_ci import bot as B, guard  # noqa: E402
from noosforge_ci.config import Host, RepoCfg  # noqa: E402

FIXTURES = HERE / "fixtures"
DIGEST = "python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
REPO = "Noosforge-Laboratory/testrepo"

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
d = os.environ.get("FAKE_DIR") or os.path.dirname(os.path.abspath(__file__))
a = sys.argv[1:]
assert a[0] == "api", a
path = a[1] if a[1] != "-X" else a[3]
method = a[2] if a[1] == "-X" else "GET"
fields = {}
for i, x in enumerate(a):
    if x == "-f":
        k, v = a[i + 1].split("=", 1); fields[k] = v
def rec(kind, **kw):
    with open(d + "/gh.jsonl", "a") as f:
        f.write(json.dumps({"kind": kind, "method": method, "path": path, **kw}) + "\n")
def load(n, default=None):
    p = d + "/" + n
    return json.load(open(p)) if os.path.exists(p) else default
if method != "GET":
    rec("write", fields=fields, env_has_token=any(k in os.environ for k in ("GH_TOKEN", "GITHUB_TOKEN")))
    if "/statuses/" in path:
        with open(d + "/posts.jsonl", "a") as f:
            f.write(json.dumps({"path": path, **fields}) + "\n")
    elif path.endswith("/comments") and method == "POST":
        c = load("comments.json", {})
        cid = len(c) + 101
        c[str(cid)] = {"body": fields["body"], "login": "bot-user"}
        json.dump(c, open(d + "/comments.json", "w")); print(cid)
    elif "/issues/comments/" in path and method == "PATCH":
        c = load("comments.json", {}); cid = path.rsplit("/", 1)[1]
        c[cid]["body"] = fields["body"]; json.dump(c, open(d + "/comments.json", "w"))
    sys.exit(0)
rec("read")
if any(x in path for x in load("fail.json", [])):
    print("gh: HTTP 502 Bad Gateway", file=sys.stderr); sys.exit(1)
if path == "user":
    print("bot-user")
elif "/branches/" in path:
    print(open(d + "/main").read().strip())
elif "pulls?state=open" in path:
    sys.stdout.write(open(d + "/prs.jsonl").read())
elif "/pulls/" in path:
    n = path.rsplit("/", 1)[1]
    jq = a[a.index("--jq") + 1] if "--jq" in a else ""
    if jq == ".head.sha":
        print(load("pr_heads.json")[n])
    else:
        row = [json.loads(l) for l in open(d + "/prs.jsonl") if l.strip() and json.loads(l)["number"] == int(n)][0]
        info = {"state": "open", "sha": row["sha"], "repo": row["repo"], "base": "/".join(path.split("/")[1:3]),
                "assoc": row["assoc"], "login": row["login"]}
        info.update(load("pr_live.json", {}).get(n, {}))
        print(json.dumps(info))
elif "/permission" in path:
    print(load("perms.json", {}).get(path.split("/")[-2], "read"))
elif "/issues/" in path and path.split("?")[0].endswith("/comments"):
    for cid, c in load("comments.json", {}).items():
        if c["body"].startswith("<!-- noosforge-ci:summary -->"):
            print(json.dumps({"id": int(cid), "login": c["login"]}))
'''

FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys, time
d = os.environ.get("FAKE_DIR") or os.path.dirname(os.path.abspath(__file__))
a = sys.argv[1:]
if a[:2] == ["--context", "default"]:
    a = a[2:]
with open(d + "/docker.jsonl", "a") as f:
    f.write(json.dumps({"argv": a, "env": sorted(os.environ)}) + "\n")
sc = json.load(open(d + "/scenario.json")) if os.path.exists(d + "/scenario.json") else {}
if a[:1] == ["run"] and "-d" in a:
    if sc.get("sidecar_fails"):
        print("boom", file=sys.stderr); sys.exit(1)
    print("sidecarid"); sys.exit(0)
if a[:1] == ["ps"]:
    print(sc.get("stale_ids", "")); sys.exit(0)
if a[:1] == ["rm"] and sc.get("hang_rm"):
    time.sleep(sc["hang_rm"])
if a[:1] == ["inspect"]:
    print("true"); sys.exit(0)
if a[:1] == ["run"]:
    cmd = a[-1]
    if sc.get("docker_125"):
        print("docker: Error response from daemon: nope " + sc.get("docker_125_text", "")); sys.exit(125)
    if "echo REACHABLE" in cmd:
        if sc.get("leak"): print("REACHABLE")
        elif sc.get("no_errno"): print("BLOCKED")
        else: print("bash: connect: No route to host\nBLOCKED")
        sys.exit(0)
    if sc.get("sleep") and sc["sleep_on"] in cmd:
        time.sleep(sc["sleep"])
    if sc.get("print_token"):
        print("token ghp_" + "A" * 36)
    for key, (code, out) in sc.get("steps", {}).items():
        if key in cmd:
            print(out); sys.exit(code)
    if "vitest" in cmd:
        print(" Tests  7 passed (7)")
    if "pytest" in cmd:
        print("12 passed, 1 skipped in 2.31s")
    sys.exit(0)
sys.exit(0)
'''


FAKE_SYSTEMCTL = r'''#!/usr/bin/env python3
import os, sys
d = os.path.dirname(os.path.abspath(__file__))
sys.exit(0 if os.path.exists(d + "/old_bot_active") else 3)      # `is-active --quiet`: 0 = active
'''


def git(*args, cwd, env=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@t", **(env or {})}).stdout.strip()


# tests must not wait for RAM (the real method stays reachable as REAL_WAIT)
REAL_WAIT = B.RepoBot.wait_for_memory
B.RepoBot.wait_for_memory = lambda *a, **k: None

JOBFILE = f'''
paths_ignore = ["docs/**", "*.md"]
watch = ["package.json"]

[job.check]
image = "{DIGEST}"
commands = [{{ run = "pip install --no-cache-dir x", network = "egress" }}, "python -m pytest -q"]
timeout = 600
memory = "1g"
cpus = "1"

[job.lint]
image = "{DIGEST}"
paths = ["src/**"]
commands = ["python -m ruff check ."]
'''


class Base(unittest.TestCase):
    """A fake origin repository + fake gh/docker on PATH. Subclasses choose the profile or job file."""
    profile = "none"
    jobfile = JOBFILE
    prefix = "noosforge-ci"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nfci-test-"))
        self.d = self.tmp / "fake"; self.d.mkdir()
        for name, body in (("gh", FAKE_GH), ("docker", FAKE_DOCKER), ("systemctl", FAKE_SYSTEMCTL)):
            p = self.d / name
            p.write_text(body); p.chmod(p.stat().st_mode | stat.S_IEXEC)
        self._env = dict(os.environ)
        self.proc = self.tmp / "proc"; self.proc.mkdir()
        self._proc_root = guard.PROC_ROOT; guard.PROC_ROOT = self.proc          # a fake /proc: the real old bot is running here
        os.environ["PATH"] = f"{self.d}:{os.environ['PATH']}"
        os.environ["FAKE_DIR"] = str(self.d)
        self.origin = self.tmp / "origin"; self.origin.mkdir()
        git("init", "-q", "-b", "main", cwd=self.origin)
        (self.origin / "docs").mkdir()
        self.seed()
        self.main = self.commit("base", {"app.txt": "1"})
        self.repo = RepoCfg(name=REPO, context_prefix=self.prefix, profile=self.profile, fetch_url=str(self.origin))
        self.host = Host(repos=[self.repo], data_dir=self.tmp / "data", lock_file=self.tmp / "heavy.lock",
                         tmpdir=str(self.tmp), lock_wait=5,
                         resolver=lambda h: ["104.16.0.34", "151.101.0.223"], disk_free=lambda p: 100 * 2**30,
                         inodes_free=lambda p: 10**7, mem_available=lambda: 4000, sample_interval=0.2,
                         egress_script=ROOT / "noosforge_ci/data/egress.sh")
        self.out = []
        self.set_gh(main=self.main, prs=[])

    def seed(self):
        if self.jobfile:
            (self.origin / ".noosforge-ci.toml").write_text(self.jobfile)

    def tearDown(self):
        guard.PROC_ROOT = self._proc_root
        os.environ.clear(); os.environ.update(self._env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def commit(self, msg, files, remove=()):
        for r in remove:
            (self.origin / r).unlink()
        for n, c in files.items():
            (self.origin / n).parent.mkdir(parents=True, exist_ok=True)
            (self.origin / n).write_text(c)
        git("add", "-A", cwd=self.origin); git("commit", "-q", "-m", msg, "--allow-empty", cwd=self.origin)
        return git("rev-parse", "HEAD", cwd=self.origin)

    def pr_commit(self, number, files, msg="pr", remove=(), symlinks=None):
        self.n = getattr(self, "n", 0) + 1
        git("checkout", "-q", "-b", f"pr{number}-{self.n}", self.main, cwd=self.origin)
        for name, target in (symlinks or {}).items():
            (self.origin / name).parent.mkdir(parents=True, exist_ok=True)
            if (self.origin / name).exists() or (self.origin / name).is_symlink():
                (self.origin / name).unlink()
            os.symlink(target, self.origin / name)
        sha = self.commit(msg, files, remove)
        git("update-ref", f"refs/pull/{number}/head", sha, cwd=self.origin)
        git("checkout", "-q", "main", cwd=self.origin)
        return sha

    def advance_main(self, files, msg="next", remove=()):
        self.main = self.commit(msg, files, remove)
        (self.d / "main").write_text(self.main)
        return self.main

    def set_gh(self, main, prs, perms=None):
        """prs: [(number, sha)] or [(number, sha, {overrides})]; the default author is an OWNER of this repo."""
        (self.d / "main").write_text(main)
        rows = []
        for t in prs:
            row = {"number": t[0], "sha": t[1], "draft": False, "repo": REPO, "assoc": "OWNER", "login": "owner"}
            row.update(t[2] if len(t) > 2 else {})
            rows.append(row)
        (self.d / "prs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        (self.d / "pr_heads.json").write_text(json.dumps({str(r["number"]): r["sha"] for r in rows}))
        (self.d / "perms.json").write_text(json.dumps(perms or {}))

    def live(self, number, **over):
        """What the PR looks like when it is re-read right before checkout (gh pulls/N)."""
        p = self.d / "pr_live.json"
        cur = json.loads(p.read_text()) if p.exists() else {}
        cur.setdefault(str(number), {}).update(over)
        p.write_text(json.dumps(cur))

    def gh_fail(self, *parts):
        (self.d / "fail.json").write_text(json.dumps(list(parts)))

    def gh_reads(self, needle):
        p = self.d / "gh.jsonl"
        return len([1 for l in p.read_text().splitlines() if needle in json.loads(l)["path"]]) if p.exists() else 0

    def scenario(self, **kw):
        (self.d / "scenario.json").write_text(json.dumps(kw))

    def posts(self):
        p = self.d / "posts.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def gh_writes(self):
        p = self.d / "gh.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines() if '"write"' in l] if p.exists() else []

    def comments(self):
        p = self.d / "comments.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def docker_calls(self):
        p = self.d / "docker.jsonl"
        return [json.loads(l)["argv"] for l in p.read_text().splitlines()] if p.exists() else []

    def docker_envs(self):
        p = self.d / "docker.jsonl"
        return [json.loads(l)["env"] for l in p.read_text().splitlines()] if p.exists() else []

    def bot(self, dry=False):
        return B.Bot(self.host, dry_run=dry, out=self.out.append)

    def rbot(self, dry=False):
        return self.bot(dry).repos[0]

    def ctx(self, name):
        return f"{self.prefix}/{name}"


class NoospireBase(Base):
    """Fake noospire repository (profile `noospire`, contexts local-ci/dash and local-ci/runner)."""
    profile = "noospire"
    prefix = "local-ci"
    jobfile = None

    def seed(self):
        (self.origin / ".github/workflows").mkdir(parents=True)
        shutil.copy(FIXTURES / "noospire-ci.yml", self.origin / ".github/workflows/ci.yml")
        (self.origin / "runner").mkdir(); (self.origin / "runner/requirements.txt").write_text("httpx==1\n")
        (self.origin / "backend").mkdir(); (self.origin / "backend/requirements-dev.txt").write_text("-r requirements.txt\npytest==9.2.0\n")
