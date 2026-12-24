"""Statuses, the optional summary comment, and the optional GitHub App (check runs) mode."""
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.helpers import Base, REPO, git
from noosforge_ci import bot as B
from noosforge_ci.config import AppCfg
from noosforge_ci.github import AppAuth, summary_body, SUMMARY_MARKER
from noosforge_ci.redact import clear_literals


class Comment(Base):
    def pr(self, n=5, files=None):
        sha = self.pr_commit(n, files or {"src/a.py": str(self.n if hasattr(self, "n") else 0)})
        self.set_gh(main=self.main, prs=[(n, sha)])
        return sha

    def test_comment_is_off_by_default(self):
        self.assertFalse(self.repo.comment)
        self.pr()
        self.bot().run_once()
        self.assertEqual(self.comments(), {})
        self.assertEqual([w for w in self.gh_writes() if "comments" in w["path"]], [])

    def test_one_comment_edited_in_place_never_repeated(self):
        self.repo.comment = True
        sha1 = self.pr(5, {"src/a.py": "1"})
        self.bot().run_once()
        cs = self.comments()
        self.assertEqual(len(cs), 1)
        cid, c = next(iter(cs.items()))
        self.assertTrue(c["body"].startswith(SUMMARY_MARKER))
        # a new push to the same PR: edited in place, still one comment
        sha2 = self.pr_commit(5, {"src/a.py": "2"})
        self.set_gh(main=self.main, prs=[(5, sha2)])
        self.bot().run_once()
        cs = self.comments()
        self.assertEqual(list(cs), [cid])
        self.assertIn(sha2[:12], cs[cid]["body"]); self.assertNotIn(sha1[:12], cs[cid]["body"])
        methods = [(w["method"], w["path"].rsplit("/", 1)[-1]) for w in self.gh_writes() if "comments" in w["path"]]
        self.assertEqual(methods.count(("POST", "comments")), 1)
        self.assertIn(("PATCH", cid), methods)

    def test_a_lost_state_finds_the_existing_comment_instead_of_duplicating(self):
        self.repo.comment = True
        self.pr(5, {"src/a.py": "1"})
        self.bot().run_once()
        os.unlink(self.host.paths(self.repo).state_file)
        sha2 = self.pr_commit(5, {"src/a.py": "2"}); self.set_gh(main=self.main, prs=[(5, sha2)])
        self.bot().run_once()
        self.assertEqual(len(self.comments()), 1)

    def test_another_users_marker_comment_is_never_edited(self):
        self.repo.comment = True
        (self.d / "comments.json").write_text(json.dumps({"900": {"body": SUMMARY_MARKER + "\nfake", "login": "someone-else"}}))
        self.pr(5, {"src/a.py": "1"})
        self.bot().run_once()
        cs = self.comments()
        self.assertEqual(cs["900"]["body"], SUMMARY_MARKER + "\nfake")
        self.assertEqual(len(cs), 2)

    def test_comment_has_no_mentions_and_no_log_text(self):
        self.repo.comment = True
        self.scenario(steps={"pytest": [1, "TRACEBACK secret-log-line @someone please see"]})
        self.pr(5, {"src/a.py": "1"})
        self.bot().run_once()
        body = next(iter(self.comments().values()))["body"]
        self.assertNotIn("@", body)
        self.assertNotIn("TRACEBACK", body); self.assertNotIn("secret-log-line", body)
        self.assertIn("| check | failure |", body)
        self.assertRegex(body, r"\| check \| failure \| (-|\d+s) \| `[0-9a-f]{12}` \|")

    def test_summary_body_strips_mentions_from_names(self):
        b = summary_body("abc@def1234567890", [("@octocat job", "success", 12.4, "ab@cd")])
        self.assertNotIn("@", b)
        self.assertIn("12s", b)

    def test_main_commits_get_no_comment(self):
        self.repo.comment = True
        self.bot().run_once()
        self.assertEqual(self.comments(), {})


# ---------------------------------------------------------------------------------------------- App mode

class FakeTransport:
    def __init__(self):
        self.calls = []
        self.runs = 0

    def __call__(self, method, url, headers, body):
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": json.loads(body) if body else None})
        path = url.split("api.github.com", 1)[1]
        if path.endswith("/installation"):
            return 200, b'{"id": 77}'
        if "/access_tokens" in path:
            return 201, b'{"token": "ghs_INSTALLATIONTOKEN0123456789abcdef"}'
        if path.endswith("/check-runs") and method == "POST":
            self.runs += 1
            return 201, json.dumps({"id": 1000 + self.runs}).encode()
        if "/check-runs/" in path and method == "PATCH":
            return 200, b"{}"
        if path.endswith("/comments") and method == "POST":
            return 201, b'{"id": 555}'
        if "/issues/comments/" in path:
            return 200, b"{}"
        return 404, b'{"message":"nope"}'


def make_key(path: Path):
    subprocess.run(["openssl", "genrsa", "-out", str(path), "2048"], check=True, capture_output=True)
    os.chmod(path, 0o600)
    pub = subprocess.run(["openssl", "pkey", "-in", str(path), "-pubout"], check=True, capture_output=True).stdout
    return pub


@unittest.skipUnless(subprocess.run(["which", "openssl"], capture_output=True).returncode == 0, "openssl needed")
class AppMode(Base):
    def setUp(self):
        super().setUp()
        self.key = self.tmp / "app-key.pem"
        self.pub = make_key(self.key)
        self.pem_body = [l for l in self.key.read_text().splitlines() if not l.startswith("-----")]
        self.host.app = AppCfg(app_id=4242, private_key_file=self.key, api_url="https://api.github.com")
        self.transport = FakeTransport()
        self.auth = AppAuth(self.host.app, transport=self.transport)
        clear_literals()

    def tearDown(self):
        clear_literals()
        super().tearDown()

    def bot(self, dry=False):
        return B.Bot(self.host, dry_run=dry, out=self.out.append, auth=self.auth)

    def everything(self):
        logs = "".join(p.read_text() for p in self.tmp.rglob("*.log"))
        return "\n".join(self.out) + logs + json.dumps(self.transport.calls) + json.dumps(self.docker_calls())

    def test_check_runs_replace_statuses(self):
        self.bot().run_once()
        self.assertEqual(self.posts(), [])                              # no gh statuses in App mode
        posts = [c for c in self.transport.calls if c["url"].endswith("/check-runs")]
        patches = [c for c in self.transport.calls if c["method"] == "PATCH"]
        self.assertTrue(posts and patches)
        first = [c for c in posts if c["body"]["status"] == "in_progress"][0]["body"]
        self.assertEqual((first["status"], first["head_sha"]), ("in_progress", self.main))
        self.assertTrue(first["name"].startswith("noosforge-ci/"))
        done = patches[-1]["body"]
        self.assertEqual((done["status"], done["conclusion"]), ("completed", "success"))
        s = done["output"]["summary"]
        for field in ("**Job:**", "**Result:**", "**Duration:**", "**Log id:**"):
            self.assertIn(field, s)
        self.assertIn(self.main[:12], s)

    def test_failure_conclusion_and_no_log_text(self):
        self.scenario(steps={"pytest": [1, "SECRET-LOG-LINE"]})
        self.bot().run_once()
        done = [c["body"] for c in self.transport.calls if c["method"] == "PATCH"]
        self.assertIn("failure", [d["conclusion"] for d in done])
        self.assertNotIn("SECRET-LOG-LINE", json.dumps(self.transport.calls))

    def test_jwt_is_signed_with_the_key_and_installation_token_is_used_for_writes(self):
        self.bot().run_once()
        jwt_calls = [c for c in self.transport.calls if c["url"].endswith("/installation") or "/access_tokens" in c["url"]]
        write_calls = [c for c in self.transport.calls if "/check-runs" in c["url"]]
        token = jwt_calls[0]["headers"]["Authorization"].split()[1]
        h, p, sig = token.split(".")
        import base64
        pad = lambda s: s + "=" * (-len(s) % 4)
        claims = json.loads(base64.urlsafe_b64decode(pad(p)))
        self.assertEqual(claims["iss"], "4242"); self.assertLess(claims["exp"] - claims["iat"], 660)
        pubf = self.tmp / "pub.pem"; pubf.write_bytes(self.pub)
        sigf = self.tmp / "sig.bin"; sigf.write_bytes(base64.urlsafe_b64decode(pad(sig)))
        r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(pubf), "-signature", str(sigf)], input=f"{h}.{p}".encode(), capture_output=True)
        self.assertEqual(r.returncode, 0, r.stdout)
        for c in write_calls:
            self.assertEqual(c["headers"]["Authorization"], "Bearer ghs_INSTALLATIONTOKEN0123456789abcdef")
        self.assertEqual(len([c for c in jwt_calls if c["url"].endswith("/access_tokens")]), 1)   # token is cached

    def test_the_private_key_is_never_printed_logged_copied_or_sent(self):
        self.bot().run_once()
        blob = self.everything()
        for line in self.pem_body:
            self.assertNotIn(line, blob)
        self.assertNotIn("PRIVATE KEY", blob)
        self.assertNotIn(str(self.key), blob)                           # not even the path
        self.assertNotIn(str(self.key), repr(self.host.app))
        # nothing copied into the data dir
        for p in (self.tmp / "data").rglob("*"):
            if p.is_file():
                self.assertNotIn("PRIVATE KEY", p.read_text(errors="replace"))
        # the key file is only ever opened by openssl: the bot process never read it
        import noosforge_ci.github as G, inspect
        src = inspect.getsource(G)
        self.assertNotIn("private_key_file.read", src); self.assertNotIn("open(self.app.private_key_file", src)

    def test_installation_token_printed_by_pr_code_is_redacted(self):
        self.bot().run_once()                                           # registers the literal token
        from noosforge_ci.redact import redact
        self.assertNotIn("INSTALLATIONTOKEN", redact("oops ghs_INSTALLATIONTOKEN0123456789abcdef"))

    def test_a_bad_key_gives_an_error_that_names_neither_path_nor_content(self):
        self.key.write_text("not a key")
        self.bot().run_once()
        self.assertEqual(self.posts(), [])
        blob = self.everything()
        self.assertNotIn(str(self.key), blob); self.assertIn("could not sign", blob)

    def test_no_token_in_containers_in_app_mode(self):
        self.bot().run_once()
        self.assertNotIn("ghs_", json.dumps(self.docker_calls()))
        self.assertNotIn("INSTALLATION", json.dumps(self.docker_calls()))

    def test_comment_through_the_app(self):
        self.repo.comment = True
        sha = self.pr_commit(5, {"src/a.py": "1"}); self.set_gh(main=self.main, prs=[(5, sha)])
        self.bot().run_once()
        posts = [c for c in self.transport.calls if c["url"].endswith("/issues/5/comments")]
        self.assertEqual(len(posts), 1)
        self.assertNotIn("@", posts[0]["body"]["body"])

    def test_dry_run_in_app_mode_makes_no_api_call(self):
        self.bot(dry=True).run_once()
        self.assertEqual(self.transport.calls, [])

    def test_app_mode_is_off_without_config(self):
        self.host.app = None
        self.transport.calls.clear()
        self.bot().run_once()
        self.assertEqual(self.transport.calls, [])
        self.assertTrue(self.posts())


if __name__ == "__main__":
    unittest.main()
