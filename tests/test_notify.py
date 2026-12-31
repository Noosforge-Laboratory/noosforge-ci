import contextlib
import http.server
import io
import json
import threading
import unittest
from pathlib import Path

from noosforge_ci import cli, notify
from noosforge_ci.config import ConfigError, NotifyCfg, parse_config
from noosforge_ci.redact import clear_literals
from noosforge_ci.state import State
from tests.helpers import Base

TOKEN = "123456789:" + "A" * 35
BAD = {"steps": {"pytest": [1, "3 passed, 2 failed in 1.0s"]}}


class Notify(Base):
    def setUp(self):
        super().setUp()
        self.sent, self.down = [], set()
        (self.tmp / "tg").write_text(TOKEN + "\n"); (self.tmp / "tg").chmod(0o600)
        (self.tmp / "hook").write_text("https://hooks.example/abc-secret-abc\n"); (self.tmp / "hook").chmod(0o600)
        def post(url, payload):
            name = "telegram" if "telegram" in url else "webhook"
            if name in self.down:
                raise notify.NotifyError("HTTP 500")
            self.sent.append((name, url, payload))
        self.host.notify = NotifyCfg(self.tmp / "tg", "42", self.tmp / "hook", "json", False, post)
        self.addCleanup(clear_literals)

    def texts(self, name="telegram"):
        return [p["text"] for n, _, p in self.sent if n == name]

    def test_red_once_then_green_once(self):
        self.bot().run_once()
        self.assertEqual(self.sent, [])                                  # the first green is silent
        self.scenario(**BAD); red = self.advance_main({"a.py": "1"}); self.bot().run_once()
        self.advance_main({"a.py": "2"}); self.bot().run_once()          # still red: nothing new to say
        self.assertEqual(len(self.texts()), 1)
        self.assertIn("main: red", self.texts()[0]); self.assertIn("noosforge-ci/check: step 2/2 failed", self.texts()[0])
        self.assertIn(red, self.texts()[0])
        self.scenario(); self.advance_main({"a.py": "3"}); self.bot().run_once(); self.bot().run_once()
        self.assertEqual(len(self.texts()), 2); self.assertIn("green again", self.texts()[1])
        hook = [p for n, _, p in self.sent if n == "webhook"]
        self.assertEqual([h["state"] for h in hook], ["red", "green"])
        self.assertEqual(hook[0]["failed"][0]["check"], "noosforge-ci/check")

    def test_a_channel_that_was_down_gets_it_later_and_the_other_only_once(self):
        self.down = {"webhook"}
        self.scenario(**BAD); self.bot().run_once(); self.bot().run_once()
        self.assertEqual((len(self.texts()), len(self.texts("webhook"))), (1, 0))
        self.assertTrue(any("webhook message not sent" in l for l in self.out))
        self.assertNotIn("abc-secret-abc", "\n".join(self.out))
        self.down = set(); self.bot().run_once()
        self.assertEqual((len(self.texts()), len(self.texts("webhook"))), (1, 1))

    def test_pull_requests_only_when_asked(self):
        self.bot().run_once(); self.scenario(**BAD)
        sha = self.pr_commit(7, {"b.py": "1"}); self.set_gh(self.main, [(7, sha)]); self.bot().run_once()
        self.assertEqual(self.sent, [])
        self.host.notify.pull_requests = True
        sha = self.pr_commit(7, {"b.py": "2"}); self.set_gh(self.main, [(7, sha)]); self.bot().run_once()
        self.assertIn("PR #7: red", self.texts()[0])
        self.set_gh(self.main, []); self.bot().run_once()                # closed while red: forgotten, no message
        st = State(self.host.paths(self.repo).state_file).data
        self.assertEqual(len(self.texts()), 1); self.assertNotIn("pr-7", st["verdicts"]); self.assertNotIn("telegram|pr-7", st["told"])

    def test_one_job_or_a_dry_run_says_nothing(self):
        self.scenario(**BAD)
        self.rbot().check("main", only="check"); self.rbot(dry=True).check("main")
        self.assertEqual(self.sent, [])

    def test_errors_of_the_bot_itself_are_told_after_the_last_attempt(self):
        self.scenario(leak=True)
        for _ in range(3):
            self.assertEqual(self.sent, []); self.bot().run_once()
        self.assertIn("main: red", self.texts()[0])

    def test_job_output_is_redacted(self):
        ev = notify.make_event("a/b", "main", notify.verdict_of("f" * 40, {"x": ("failure", "token ghp_" + "A" * 36)}))
        self.assertNotIn("ghp_", json.dumps(ev))

    def test_formats(self):
        for form, keys in (("discord", {"content", "allowed_mentions"}), ("slack", {"text"})):
            self.sent.clear(); self.host.notify.webhook_format = form; self.assertTrue(notify.send_test(self.host, self.out.append))
            self.assertEqual(set(self.sent[1][2]), keys)

    def test_secret_files_must_be_private_and_the_address_https(self):
        (self.tmp / "tg").chmod(0o644)
        (self.tmp / "hook").write_text("http://example.com/x")
        self.assertFalse(notify.send_test(self.host, self.out.append))
        self.assertIn("chmod 600", self.out[-2]); self.assertIn("https", self.out[-1]); self.assertEqual(self.sent, [])

    def test_real_post_and_no_redirect(self):
        got = []
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(302 if self.path == "/away" else 200)
                if self.path == "/away": self.send_header("Location", "/other")
                self.send_header("Content-Length", "0"); self.end_headers()
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_port}"
        notify.post_json(base + "/ok", {"text": "é"})
        with self.assertRaisesRegex(notify.NotifyError, "^HTTP 302$"):
            notify.post_json(base + "/away", {})
        self.assertEqual([g[0] for g in got], ["/ok", "/away"]); self.assertEqual(got[0][1], {"text": "é"})
        with self.assertRaises(notify.NotifyError) as cm:
            notify.post_json("http://127.0.0.1:1/secret-part", {})
        self.assertNotIn("secret-part", str(cm.exception))


class NotifyConfig(unittest.TestCase):
    def test_config(self):
        self.assertIsNone(parse_config("").notify)                       # off by default
        n = parse_config('[notify]\ntelegram_token_file = "~/t"\ntelegram_chat = "-100123"').notify
        self.assertEqual((n.telegram_token_file, n.telegram_chat, n.pull_requests), (Path.home() / "t", "-100123", False))
        for text, frag in (('', "set telegram"), ('telegram_chat = "1"', "go together"), ('webhook_url_file = "x"', "absolute"),
                           ('webhook_url_file = "/x"\nwebhook_format = "xml"', "webhook_format"), ('webhook_url = "https://x"', "unknown key"),
                           ('telegram_token_file = "/x"\ntelegram_chat = "a b"', "telegram_chat")):
            with self.assertRaises(ConfigError) as cm:
                parse_config("[notify]\n" + text)
            self.assertIn(frag, str(cm.exception))


if __name__ == "__main__":
    unittest.main()
