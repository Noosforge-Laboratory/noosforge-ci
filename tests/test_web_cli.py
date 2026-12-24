"""The read-only local status page and the command line."""
import http.client
import io
import json
import os
import re
import threading
import unittest
from contextlib import redirect_stdout, redirect_stderr

from tests.helpers import Base, ROOT, REPO, DIGEST
from tests.test_release import RELEASE_FILE
from noosforge_ci import web, cli


class Web(Base):
    jobfile = RELEASE_FILE

    def seed(self):
        super().seed()
        (self.origin / "dist").mkdir(); (self.origin / "dist/app.js").write_text("b")
        (self.origin / "migrations").mkdir(); (self.origin / "migrations/0001.sql").write_text("1")

    def setUp(self):
        super().setUp()
        self.scenario(print_token=True)
        self.bot().run_once()
        self.srv = web.make_server(self.host, 0)
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True); self.t.start()

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close()
        super().tearDown()

    def req(self, method, path, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, headers={"Host": host or f"127.0.0.1:{self.port}"})
        r = c.getresponse(); body = r.read().decode(); c.close()
        return r.status, dict(r.getheaders()), body

    def test_binds_to_loopback_only(self):
        self.assertEqual(self.srv.server_address[0], "127.0.0.1")
        self.assertEqual(web.BIND, "127.0.0.1")
        self.assertNotIn("0.0.0.0", (ROOT / "noosforge_ci/web.py").read_text())
        self.assertNotIn("0.0.0.0", (ROOT / "noosforge_ci/config.py").read_text())      # no way to configure another address

    def test_overview_shows_repo_results_and_links(self):
        st, h, body = self.req("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(REPO, body); self.assertIn("noosforge-ci/check", body); self.assertIn(f"/log/{self.repo.slug}/{self.main}", body)
        self.assertIn(f"/plan/{self.repo.slug}/{self.main}", body)
        self.assertIn("default-src 'none'", h["Content-Security-Policy"]); self.assertEqual(h["X-Content-Type-Options"], "nosniff")

    def test_queue_and_running_are_shown(self):
        from noosforge_ci.state import State
        st = State(self.host.paths(self.repo).state_file)
        with st.txn():
            st.data["queued"] = [{"sha": "a" * 40, "kind": "pr-9"}]
            st.data["running"] = {"b" * 40: {"kind": "main", "at": "now", "pid": 1}}
        body = self.req("GET", "/")[2]
        self.assertIn("Queue:", body); self.assertIn("pr-9", body); self.assertIn("Running:", body); self.assertIn("b" * 10, body)

    def test_log_is_served_redacted(self):
        raw = (self.host.paths(self.repo).log_dir / f"{self.main}.log")
        raw.write_text(raw.read_text() + "later leak ghp_" + "L" * 36 + " and token=hunter2hunter2\n")      # even if it got into the file
        st, h, body = self.req("GET", f"/log/{self.repo.slug}/{self.main}")
        self.assertEqual(st, 200); self.assertTrue(h["Content-Type"].startswith("text/plain"))
        self.assertNotIn("LLLL", body); self.assertNotIn("hunter2hunter2", body); self.assertNotIn("A" * 36, body)
        self.assertIn("[REDACTED]", body)

    def test_plan_page(self):
        st, _, body = self.req("GET", f"/plan/{self.repo.slug}/{self.main}")
        self.assertEqual(st, 200); self.assertIn("Nothing was deployed", body); self.assertIn("Rollback names", body)

    def test_read_only(self):
        for m in ("POST", "PUT", "DELETE", "PATCH"):
            self.assertEqual(self.req(m, "/")[0], 405, m)
        self.assertEqual(self.req("GET", "/api/status")[0], 200)
        data = json.loads(self.req("GET", "/api/status")[2])
        self.assertEqual(data["repos"][0]["repo"], REPO)

    def test_unknown_paths_and_traversal(self):
        for p in ("/nope", f"/log/{self.repo.slug}/../../../etc/passwd", "/log/other__repo/" + "a" * 40, f"/log/{self.repo.slug}/zzzzzzz",
                  f"/log/..%2F..%2Fetc/passwd", "/plan/" + self.repo.slug + "/..%2Fx"):
            self.assertEqual(self.req("GET", p)[0], 404, p)

    def test_dns_rebinding_host_is_refused(self):
        self.assertEqual(self.req("GET", "/", host="evil.example.com")[0], 403)
        self.assertEqual(self.req("GET", "/", host=f"localhost:{self.port}")[0], 200)

    def test_html_is_escaped(self):
        from noosforge_ci.state import State
        st = State(self.host.paths(self.repo).state_file)
        with st.txn():
            st.data["checked"]["c" * 40] = {"kind": "main", "at": "t", "results": {"x/<script>alert(1)</script>": ["success", "<img src=x onerror=alert(1)>"]}}
        body = self.req("GET", "/")[2]
        self.assertNotIn("<script>alert", body); self.assertNotIn("<img src=x", body)


class Cli(Base):
    def write_config(self, extra=""):
        p = self.tmp / "config.toml"
        p.write_text(f'''[bot]
data_dir = "{self.tmp}/data"
tmpdir = "{self.tmp}"
[gates]
lock_file = "{self.tmp}/heavy.lock"
[[repo]]
name = "{REPO}"
context_prefix = "noosforge-ci"
{extra}
''')
        return str(p)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(list(args))
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue(), err.getvalue()

    def test_check_config_ok_and_errors(self):
        code, out, _ = self.run_cli("--config", self.write_config(), "check-config")
        self.assertEqual(code, 0); self.assertIn("config OK", out); self.assertIn("App mode: off", out)
        code, _, err = self.run_cli("--config", self.write_config("bogus = 1"), "check-config")
        self.assertEqual(code, 2); self.assertIn("unknown key", err)
        code, _, err = self.run_cli("--config", str(self.tmp / "missing.toml"), "status")
        self.assertEqual(code, 2)

    def test_check_config_app_mode_does_not_read_the_key(self):
        key = self.tmp / "k.pem"; key.write_text("-----BEGIN RSA PRIVATE KEY-----\nSUPERSECRETBODY\n-----END RSA PRIVATE KEY-----\n")
        cfg = self.write_config()
        with open(cfg, "a") as f:
            f.write(f'\n[github_app]\napp_id = 5\nprivate_key_file = "{key}"\n')
        code, out, err = self.run_cli("--config", cfg, "check-config")
        self.assertEqual(code, 0); self.assertIn("App mode: ON", out)
        self.assertNotIn("SUPERSECRETBODY", out + err); self.assertNotIn(str(key), out + err)

    def test_run_once_dry_run_posts_nothing(self):
        cfg = self.write_config()
        from noosforge_ci import cli as C
        orig = C.load_config
        C.load_config = lambda p: (setattr(self.host, "repos", self.host.repos), self.host)[1]
        try:
            code, out, err = self.run_cli("--config", cfg, "run-once", "--dry-run")
        finally:
            C.load_config = orig
        self.assertEqual(code, 0, err)
        self.assertEqual(self.posts(), []); self.assertEqual(self.gh_writes(), [])
        self.assertIn("[dry-run] status", out)

    def test_status_command(self):
        self.bot().run_once()
        from noosforge_ci import cli as C
        orig = C.load_config; C.load_config = lambda p: self.host
        try:
            code, out, _ = self.run_cli("--config", "x", "status")
        finally:
            C.load_config = orig
        self.assertEqual(code, 0); self.assertIn(self.main[:10], out); self.assertIn("check=success", out)

    def test_subcommands_exist(self):
        code, out, _ = self.run_cli("--help")
        for c in ("run-once", "daemon", "serve", "status", "check", "release-check"):
            self.assertIn(c, out)
        for c in ("run-once", "daemon", "check", "release-check"):
            _, o, _ = self.run_cli(c, "--help")
            self.assertIn("--dry-run", o, c)


if __name__ == "__main__":
    unittest.main()
