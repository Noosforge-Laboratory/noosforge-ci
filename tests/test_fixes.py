"""Review round 1: trust timing (M1), never beside the old bot (M2), artifacts (L1), docs-only ranges and missing
inputs (L3), git fsck (L4), safe install (L5), HEAD (L6), redacted errors (L7), helper-file origins (T2)."""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import unittest
from pathlib import Path

from tests.helpers import Base, NoospireBase, REPO, DIGEST, FIXTURES, ROOT, git
from tests.test_release import RELEASE_FILE
from noosforge_ci import bot as B, guard, web, cli
from noosforge_ci.config import DATA_SRC
from noosforge_ci.github import PERM_TTL
from noosforge_ci.release import list_artifacts
from noosforge_ci.source import Source, run_git


class FakeClock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


class MainRecheck(Base):
    """The default branch is looked at again right before its job's checkout, like a PR."""
    def ran(self, sha):
        return [c for c in self.docker_calls() if c[:1] == ["run"] and f"-{sha[:8]}" in " ".join(c)]

    def run_with_hook(self, hook):
        orig = B.Locks.acquire
        def acquire(lk):
            fh = orig(lk); hook(); return fh
        B.Locks.acquire = acquire
        try:
            self.bot().run_once()
        finally:
            B.Locks.acquire = orig

    def test_a_main_that_moved_during_the_lock_wait_is_not_run(self):
        self.set_gh(main=self.main, prs=[])
        self.run_with_hook(lambda: (self.d / "main").write_text("e" * 40))
        self.assertFalse(self.ran(self.main))
        # Only the static skips (posted before the lock, true of that commit) reach GitHub: nothing pending and no checked result.
        self.assertFalse([p for p in self.posts() if p["path"].endswith(self.main) and "skipped" not in p.get("description", "")])
        self.assertIn("main moved (eeeeeeee)", "\n".join(self.out))

    def test_an_api_error_at_the_main_recheck_defers_without_posting(self):
        self.set_gh(main=self.main, prs=[])
        self.run_with_hook(lambda: self.gh_fail("/branches/"))
        self.assertFalse(self.ran(self.main))
        # Only the static skips (posted before the lock, true of that commit) reach GitHub: nothing pending and no checked result.
        self.assertFalse([p for p in self.posts() if p["path"].endswith(self.main) and "skipped" not in p.get("description", "")])
        self.assertIn("deferred: cannot re-check main", "\n".join(self.out))

    def test_a_main_still_at_the_same_head_runs(self):
        self.set_gh(main=self.main, prs=[])
        self.bot().run_once()
        self.assertTrue(self.ran(self.main))
        self.assertTrue([p for p in self.posts() if p["path"].endswith(self.main)])


class TrustTiming(Base):
    def collab_pr(self, n, perm="write", login="writer"):
        sha = self.pr_commit(n, {f"src/f{n}.py": str(n)})
        self.set_gh(main=self.main, prs=[(n, sha, {"assoc": "COLLABORATOR", "login": login})], perms={login: perm})
        return sha

    def ran(self, sha):
        return [c for c in self.docker_calls() if c[:1] == ["run"] and f"-{sha[:8]}" in " ".join(c)]

    def test_a_downgrade_between_polls_is_refused_once_the_ttl_passes(self):
        clock = FakeClock()
        b = self.bot(); rb = b.repos[0]; rb.clock = clock
        sha1 = self.collab_pr(1)
        b.run_once()
        self.assertTrue(self.ran(sha1))
        # downgraded on GitHub; a new push arrives. Inside the TTL the cached answer still applies at discovery ...
        sha2 = self.collab_pr(2, perm="read")
        clock.t += PERM_TTL - 10
        n0 = self.gh_reads("/permission")
        self.assertIn(sha2, [s for s, _ in rb.discover()])
        self.assertEqual(self.gh_reads("/permission"), n0)
        # ... and once the TTL has passed the permission is looked up again and the PR is refused at discovery
        clock.t += 20
        self.assertNotIn(sha2, [s for s, _ in rb.discover()])
        self.assertEqual(self.gh_reads("/permission"), n0 + 1)
        self.assertIn("collaborator without write access (read)", "\n".join(self.out))
        b.run_once()
        self.assertFalse(self.ran(sha2)); self.assertFalse([p for p in self.posts() if p["path"].endswith(sha2)])

    def test_a_downgrade_during_the_lock_wait_is_refused_at_the_recheck(self):
        sha = self.collab_pr(3)
        orig = B.Locks.acquire
        def acquire(lk):
            fh = orig(lk)
            (self.d / "perms.json").write_text(json.dumps({"writer": "read"}))     # downgraded while we waited
            return fh
        B.Locks.acquire = acquire
        try:
            self.bot().run_once()
        finally:
            B.Locks.acquire = orig
        self.assertFalse(self.ran(sha))
        self.assertFalse([p for p in self.posts() if p["path"].endswith(sha)])     # nothing posted, not even pending
        self.assertIn("no longer trusted", "\n".join(self.out))
        self.assertEqual(State_checked(self), {self.main})                          # only main was recorded

    def test_an_api_error_is_not_cached_and_the_next_poll_runs_the_job(self):
        sha = self.collab_pr(4)
        self.gh_fail("/permission")
        b = self.bot()
        b.run_once()
        self.assertFalse(self.ran(sha))
        self.assertFalse([p for p in self.posts() if p["path"].endswith(sha)])     # no refusal status for 'unknown'
        self.assertIn("trust unknown, will retry next poll", "\n".join(self.out))
        self.assertEqual(b.repos[0].perm_cache, {})                                 # never cached
        (self.d / "fail.json").write_text("[]")
        b.run_once()
        self.assertTrue(self.ran(sha))

    def test_an_unparsable_permission_reply_is_unknown_too(self):
        from noosforge_ci.github import GitHub, Unknown
        gh = GitHub(self.host, self.repo)
        gh.api = lambda *a, **k: "<html>rate limited</html>"
        with self.assertRaises(Unknown):
            gh.permission("writer")

    def test_a_head_that_moved_during_the_lock_wait_is_not_run(self):
        sha = self.collab_pr(5)
        orig = B.Locks.acquire
        def acquire(lk):
            fh = orig(lk); self.live(5, sha="f" * 40); return fh
        B.Locks.acquire = acquire
        try:
            self.bot().run_once()
        finally:
            B.Locks.acquire = orig
        self.assertFalse(self.ran(sha)); self.assertFalse([p for p in self.posts() if p["path"].endswith(sha)])
        self.assertIn("head moved", "\n".join(self.out))

    def test_a_head_repo_renamed_between_discovery_and_checkout_is_refused(self):
        sha = self.collab_pr(6)
        orig = B.Locks.acquire
        def acquire(lk):
            fh = orig(lk); self.live(6, repo="Noosforge-Laboratory/renamed-elsewhere"); return fh
        B.Locks.acquire = acquire
        try:
            self.bot().run_once()
        finally:
            B.Locks.acquire = orig
        self.assertFalse(self.ran(sha)); self.assertIn("head repository is no longer", "\n".join(self.out))

    def test_a_pr_closed_during_the_wait_is_not_run(self):
        sha = self.collab_pr(7)
        orig = B.Locks.acquire
        def acquire(lk):
            fh = orig(lk); self.live(7, state="closed"); return fh
        B.Locks.acquire = acquire
        try:
            self.bot().run_once()
        finally:
            B.Locks.acquire = orig
        self.assertFalse(self.ran(sha)); self.assertIn("no longer open", "\n".join(self.out))

    def test_the_recheck_never_uses_the_cache(self):
        sha = self.collab_pr(8)
        b = self.bot()
        b.run_once()
        # one lookup at discovery, one more (fresh, uncached) at the re-check
        self.assertEqual(self.gh_reads("/collaborators/writer/permission"), 2)

    def test_an_api_error_at_the_recheck_defers_without_posting(self):
        sha = self.collab_pr(9)
        orig = B.Locks.acquire
        def acquire(lk):
            fh = orig(lk); self.gh_fail("/pulls/9"); return fh
        B.Locks.acquire = acquire
        try:
            b = self.bot(); b.run_once()
        finally:
            B.Locks.acquire = orig
        self.assertFalse(self.ran(sha)); self.assertFalse([p for p in self.posts() if p["path"].endswith(sha)])
        self.assertEqual(b.repos[0].state.data["attempts"], {})                     # not a failed attempt
        (self.d / "fail.json").write_text("[]")
        b.run_once()
        self.assertTrue(self.ran(sha))


def State_checked(t):
    from noosforge_ci.state import State
    return set(State(t.host.paths(t.repo).state_file).data["checked"])


class OldBotGuard(Base):
    def run_cli(self, *args, config=None):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        out, err = io.StringIO(), io.StringIO(); code = 0
        orig = cli.load_config; cli.load_config = lambda p: self.host
        try:
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    cli.main(["--config", "x", *args])
                except SystemExit as e:
                    code = e.code or 0
        finally:
            cli.load_config = orig
        return code, out.getvalue(), err.getvalue()

    def old_active(self):
        (self.d / "old_bot_active").write_text("")

    def test_probes_are_quiet_when_the_old_bot_is_not_running(self):
        self.assertIsNone(guard.old_bot_running())

    def test_systemctl_probe(self):
        self.old_active()
        self.assertIn("noospire-local-ci.service is active", guard.old_bot_running())

    def test_process_probe(self):
        p = self.proc / "4242"; p.mkdir(); (p / "cmdline").write_bytes(b"/usr/bin/python3\0/x/bin/local_ci.py\0loop\0")
        (self.proc / "4343").mkdir(); (self.proc / "4343/cmdline").write_bytes(b"/usr/bin/vim\0notes.txt\0")
        (self.proc / "self").mkdir()
        self.assertIn("pid 4242", guard.old_bot_running())

    def test_every_posting_command_refuses_with_a_pointer_to_the_cutover_doc(self):
        self.old_active()
        for cmd in (["run-once"], ["daemon"], ["check", REPO, "main"], ["release-check", REPO]):
            code, out, err = self.run_cli(*cmd)
            self.assertEqual(code, 3, cmd); self.assertIn("docs/CUTOVER.md", err, cmd)
        self.assertEqual(self.posts(), []); self.assertFalse(self.docker_calls())

    def test_dry_run_and_read_only_commands_are_allowed_beside_the_old_bot(self):
        self.old_active()
        code, out, err = self.run_cli("run-once", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.run_cli("status")[0], 0)

    def test_check_config_reports_it_as_an_error(self):
        self.old_active()
        code, out, err = self.run_cli("check-config")
        self.assertEqual(code, 1); self.assertIn("ERROR: the old noospire bot is running", out); self.assertIn("CUTOVER", out)

    def test_runs_normally_once_the_old_bot_is_stopped(self):
        code, out, err = self.run_cli("run-once")
        self.assertEqual(code, 0, err); self.assertTrue(self.posts())

    def test_there_is_no_override_switch(self):
        import re
        flags = re.findall(r'add_argument\("(--[a-z-]+)"', (ROOT / "noosforge_ci/cli.py").read_text())
        self.assertTrue(flags)
        for f in flags:
            self.assertNotRegex(f, r"force|ignore|override|allow|skip|old")
        cfg = (ROOT / "noosforge_ci/config.py").read_text()
        self.assertNotRegex(cfg, r"old_bot|guard")                 # nothing in the host config can switch the guard off

    def test_a_second_instance_on_the_same_data_dir_is_refused(self):
        fh = guard.acquire_instance(self.host.data_dir)
        try:
            with self.assertRaises(guard.Refused):
                guard.acquire_instance(self.host.data_dir)
            code, out, err = self.run_cli("run-once", "--dry-run")
            self.assertEqual(code, 3); self.assertIn("another noosforge-ci instance", err)
        finally:
            fh.close()
        guard.acquire_instance(self.host.data_dir).close()                   # free again


class Artifacts(Base):
    jobfile = RELEASE_FILE.replace('artifacts = ["dist/**"]', 'artifacts = ["**"]\nworkdir = "dist"')

    def test_a_symlinked_artifact_root_lists_nothing_and_the_plan_records_an_error(self):
        wt = self.tmp / "wt"; (wt).mkdir(); out = self.tmp / "outside"; out.mkdir(); (out / "secret.txt").write_text("host file")
        os.symlink("../outside", wt / "dist")
        arts, err = list_artifacts(wt, "dist", ["**"])
        self.assertEqual(arts, []); self.assertIn("refused", err)

    def test_a_root_resolving_outside_the_worktree_is_refused(self):
        wt = self.tmp / "wt2"; (wt / "a").mkdir(parents=True); out = self.tmp / "o2"; out.mkdir(); (out / "s").write_text("x")
        os.symlink(str(out), wt / "a" / "b")
        arts, err = list_artifacts(wt, "a/b", ["**"])
        self.assertEqual(arts, []); self.assertIsNotNone(err)

    def test_symlinks_below_the_root_are_still_skipped(self):
        wt = self.tmp / "wt3"; (wt / "dist").mkdir(parents=True); (wt / "dist/real.js").write_text("r")
        os.symlink("/etc/passwd", wt / "dist/leak.js"); os.symlink("/etc", wt / "dist/etcdir")
        arts, err = list_artifacts(wt, "dist", ["**"])
        self.assertIsNone(err); self.assertEqual([a["path"] for a in arts], ["real.js"])

    def test_end_to_end_poc_dist_symlink_to_outside(self):
        outside = self.tmp / "outside"; outside.mkdir(); (outside / "secret.txt").write_text("host secret")
        shutil.rmtree(self.origin / "dist", ignore_errors=True)
        os.symlink(str(outside), self.origin / "dist")
        sha = self.advance_main({"web/index.js": "w2"}, msg="dist is a link")
        self.bot().run_once()
        plan = json.loads((self.host.paths(self.repo).plan_dir / f"{sha}.json").read_text())
        self.assertEqual(plan["artifacts"], []); self.assertIn("refused", plan["artifacts_error"])
        rel = [p for p in self.posts() if p["path"].endswith(sha) and p["context"].endswith("/release")][-1]
        self.assertEqual(rel["state"], "failure"); self.assertIn("refused", rel["description"])
        self.assertNotIn("secret", json.dumps(plan))

    def seed(self):
        super().seed()
        (self.origin / "dist").mkdir(exist_ok=True); (self.origin / "dist/app.js").write_text("b")


class MainRange(Base):
    def last(self):
        return [p for p in self.posts() if p["context"].endswith("/check")][-1]

    def test_a_docs_only_head_cannot_hide_an_unchecked_code_commit_before_it(self):
        self.bot().run_once()                                           # main checked once
        self.advance_main({"src/a.py": "code"}, msg="code, never checked")
        self.advance_main({"docs/x.md": "d"}, msg="docs only")
        self.bot().run_once()
        d = self.last()
        self.assertNotIn("docs-only", d["description"]); self.assertEqual(d["state"], "success")
        self.assertTrue([c for c in self.docker_calls() if c[:1] == ["run"] and "python -m pytest -q" in c[-1]][1:])

    def test_a_range_of_only_docs_commits_is_docs_only(self):
        self.bot().run_once()
        self.advance_main({"docs/a.md": "1"}); self.advance_main({"README.md": "2"})
        self.bot().run_once()
        self.assertEqual(self.last()["description"], "docs-only change, checks skipped")

    def test_without_a_previous_main_the_head_commit_alone_is_used(self):
        self.advance_main({"src/a.py": "code"}); self.advance_main({"docs/x.md": "d"})
        self.bot().run_once()
        self.assertEqual(self.last()["description"], "docs-only change, checks skipped")        # the fallback sha^..sha

    def test_a_previous_main_that_is_not_an_ancestor_falls_back(self):
        self.bot().run_once()
        from noosforge_ci.state import State
        st = State(self.host.paths(self.repo).state_file)
        with st.txn():
            st.data["last_main"] = "e" * 40                              # unknown to the mirror (rewritten history)
        self.advance_main({"docs/x.md": "d"})
        self.bot().run_once()
        self.assertEqual(self.last()["description"], "docs-only change, checks skipped")

    def test_an_error_result_does_not_become_the_base(self):
        from noosforge_ci.state import State
        st = State(self.host.paths(self.repo).state_file)
        st.record("a" * 40, "main", {"x/y": ("error", "boom")})
        self.assertEqual(State(self.host.paths(self.repo).state_file).data["last_main"], "")
        st.record("b" * 40, "main", {"x/y": ("failure", "red")})         # failed but fully checked: counts
        self.assertEqual(State(self.host.paths(self.repo).state_file).data["last_main"], "b" * 40)

    def test_a_very_long_range_runs_everything(self):
        self.bot().run_once()
        Source.MAX_RANGE_COMMITS = 2
        try:
            for i in range(4):
                self.advance_main({f"docs/{i}.md": "d"})
            self.bot().run_once()
        finally:
            Source.MAX_RANGE_COMMITS = 300
        self.assertNotIn("docs-only", self.last()["description"])


class RequiredInput(NoospireBase):
    """Same fixture as the noospire parity tests (profile `noospire`, local-ci/ contexts), new behaviour asserted by name."""
    def runner_post(self, sha):
        return [p for p in self.posts() if p["path"].endswith(sha) and p["context"] == "local-ci/runner"][-1]

    def test_requirements_deleted_by_the_change_is_a_failure_not_a_skip(self):
        sha = self.pr_commit(3, {"app/x.py": "1"}, remove=["runner/requirements.txt"])
        self.set_gh(main=self.main, prs=[(3, sha)])
        self.bot().run_once()
        r = self.runner_post(sha)
        self.assertEqual(r["state"], "failure"); self.assertTrue(r["description"].startswith("required file missing: runner/requirements.txt"))

    def test_requirements_missing_on_the_base_too_is_still_a_skip(self):
        self.advance_main({}, remove=["runner/requirements.txt"])
        self.bot().run_once()
        r = self.runner_post(self.main)
        self.assertEqual(r["state"], "success"); self.assertIn("no runner/ in this commit, skipped", r["description"])

    def test_the_old_bot_would_have_skipped_it(self):
        self.assertIn("no runner/ in this commit, skipped", (FIXTURES / "legacy_local_ci.py").read_text())


class GitFsck(Base):
    def test_fetches_pass_the_fsck_flag(self):
        captured = []
        from noosforge_ci import source
        orig = source.sh
        source.sh = lambda argv, **kw: captured.append(argv) or subprocess.CompletedProcess(argv, 0, "", "")
        try:
            run_git(self.host, self.repo, ["fetch", "u"], fetch=True); run_git(self.host, self.repo, ["status"])
        finally:
            source.sh = orig
        self.assertIn("transfer.fsckObjects=true", captured[0]); self.assertNotIn("transfer.fsckObjects=true", captured[1])

    def test_a_malformed_object_from_the_remote_is_rejected(self):
        # a tree whose entry has a zero-padded file mode: `git fsck` flags it; with transfer.fsckObjects the fetch must fail
        o = self.origin
        blob = git("hash-object", "-w", "--stdin", cwd=o, env={}) if False else subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=o, input=b"x", capture_output=True, check=True).stdout.decode().strip()
        raw = b"0100644 bad.txt\0" + bytes.fromhex(blob)
        tree = subprocess.run(["git", "hash-object", "-t", "tree", "-w", "--literally", "--stdin"], cwd=o, input=raw,
                              capture_output=True, check=True).stdout.decode().strip()
        commit = git("commit-tree", tree, "-m", "bad", cwd=o)
        git("update-ref", "refs/heads/main", commit, cwd=o)
        src = Source(self.host, self.repo, self.host.paths(self.repo))
        with self.assertRaises(RuntimeError) as cm:
            src.fetch([])
        self.assertRegex(str(cm.exception).lower(), r"fsck|zeropadded|invalid|bad")


class InstallScript(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="nfci-inst-"))
        self.work = self.tmp / "clone"; (self.work / "noosforge_ci/data").mkdir(parents=True)
        for f in (ROOT / "noosforge_ci").glob("*.py"):
            shutil.copy(f, self.work / "noosforge_ci" / f.name)
        for f in ("egress.sh", "python3.sh"):
            shutil.copy(ROOT / "noosforge_ci/data" / f, self.work / "noosforge_ci/data" / f)
        for f in ("install.sh", "noosforge-ci"):
            shutil.copy(ROOT / f, self.work / f)
        git("init", "-q", "-b", "main", cwd=self.work); git("add", "-A", cwd=self.work); git("commit", "-q", "-m", "x", cwd=self.work)   # no remote at all
        self.home = self.tmp / "home"; self.home.mkdir()
        self.env = {**os.environ, "HOME": str(self.home)}
        self.bin = self.home / ".local/share/noosforge-ci/bin"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def install(self):
        return subprocess.run(["sh", str(self.work / "install.sh")], env=self.env, capture_output=True, text=True)

    def versions(self):
        return sorted(p.name for p in (self.bin / "versions").iterdir())

    def test_installing_twice_keeps_the_old_version_and_swaps_current(self):
        r = self.install(); self.assertEqual(r.returncode, 0, r.stderr)
        v1 = self.versions(); self.assertEqual(len(v1), 1)
        self.assertEqual(os.readlink(self.bin / "current"), f"versions/{v1[0]}")
        (self.work / "noosforge_ci/data/python3.sh").write_text("#!/bin/sh\n# v2\n")
        git("commit", "-q", "-am", "v2", cwd=self.work)
        r = self.install(); self.assertEqual(r.returncode, 0, r.stderr)
        v2 = self.versions(); self.assertEqual(len(v2), 2); self.assertIn(v1[0], v2)
        self.assertTrue((self.bin / "versions" / v1[0] / "noosforge_ci/data/python3.sh").exists())     # still there for a running daemon
        self.assertNotIn("v2", (self.bin / "versions" / v1[0] / "noosforge_ci/data/python3.sh").read_text())
        new = [v for v in v2 if v != v1[0]][0]
        self.assertEqual(os.readlink(self.bin / "current"), f"versions/{new}")
        self.assertIn("v2", (self.bin / "current/noosforge_ci/data/python3.sh").read_text())
        self.assertIn("restart", r.stdout)

    def test_only_the_newest_three_versions_are_kept_and_current_is_always_one_of_them(self):
        for i in range(5):
            (self.work / "noosforge_ci/data/python3.sh").write_text(f"#!/bin/sh\n# {i}\n")
            git("commit", "-q", "-am", f"c{i}", cwd=self.work)
            self.assertEqual(self.install().returncode, 0)
        v = self.versions(); self.assertEqual(len(v), 3)
        self.assertEqual(os.readlink(self.bin / "current"), f"versions/{v[-1]}")

    def test_a_daemon_started_through_current_resolves_its_own_version(self):
        self.assertEqual(self.install().returncode, 0)
        code = "import sys; sys.path.insert(0, %r); from noosforge_ci import config; print(config.DATA_SRC)" % str(self.bin / "current")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=self.env).stdout.strip()
        self.assertIn("/versions/", out)                                  # a real path, not .../current/...
        self.assertNotIn("/current/", out)
        r = subprocess.run([sys.executable, str(self.bin / "current/noosforge-ci"), "--version"], capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_no_remote_is_needed_and_dirty_trees_are_refused(self):
        (self.work / "noosforge-ci").write_text("# dirty\n")
        r = self.install(); self.assertNotEqual(r.returncode, 0); self.assertIn("uncommitted", r.stderr)
        self.assertFalse((self.bin / "versions").exists())

    def test_nothing_else_is_created(self):
        self.install()
        self.assertFalse((self.home / ".config").exists()); self.assertFalse((self.home / ".local/share/noospire").exists())


class WebHead(Base):
    def test_head_sends_headers_and_no_body(self):
        srv = web.make_server(self.host, 0); port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def raw(method):
                s = socket.create_connection(("127.0.0.1", port), timeout=10)
                s.sendall(f"{method} /healthz HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode())
                data = b""
                while True:
                    c = s.recv(4096)
                    if not c: break
                    data += c
                s.close()
                head, _, body = data.partition(b"\r\n\r\n")
                return head.decode(), body
            head, body = raw("HEAD")
            self.assertIn("200", head.split("\r\n")[0]); self.assertIn("Content-Length: 3", head)
            self.assertEqual(body, b"")
            head, body = raw("GET")
            self.assertEqual(body, b"ok\n")
        finally:
            srv.shutdown(); srv.server_close()


class RedactedErrors(Base):
    def test_a_secret_in_docker_output_never_reaches_journal_state_or_statuses(self):
        secret = "ghp_" + "S" * 36
        self.scenario(docker_125=True, docker_125_text="could not start " + secret + " password=hunter2hunter2")
        b = self.bot()
        for _ in range(3):
            b.run_once()
        blob = "\n".join(self.out) + (self.host.paths(self.repo).state_file.read_text()) + json.dumps(self.posts()) + \
            "".join(p.read_text() for p in self.host.paths(self.repo).log_dir.glob("*.log"))
        self.assertNotIn("SSSSSS", blob); self.assertNotIn("hunter2hunter2", blob)
        self.assertIn("[REDACTED]", blob)
        self.assertTrue([p for p in self.posts() if p["state"] == "error"])           # the error path really ran


class HelperMounts(NoospireBase):
    """python3.sh, egress.sh and the pins never come from the (untrusted) work tree."""
    def test_mount_sources(self):
        pr = self.pr_commit(3, {"python3.sh": "evil", "egress.sh": "evil", "src/x.py": "1"})
        self.set_gh(main=self.main, prs=[(3, pr)])
        self.bot().run_once()
        work = str(self.host.paths(self.repo).work_dir)
        srcs = {}
        for c in self.docker_calls():
            for i, a in enumerate(c):
                if a == "--mount":
                    m = dict(kv.split("=", 1) for kv in c[i + 1].split(",") if "=" in kv)
                    srcs.setdefault(m["dst"], set()).add(m["src"])
        self.assertEqual(srcs["/usr/bin/python3"], {str(DATA_SRC / "python3.sh")})
        self.assertEqual(srcs["/egress.sh"], {str(self.host.egress_script)})
        self.assertEqual(self.host.egress_script, DATA_SRC / "egress.sh")
        for p in srcs["/ci/pins"]:
            self.assertTrue(p.startswith(str(self.tmp / "nfci-pins-")), p)
        for dst, paths in srcs.items():
            if dst != "/ci/work":
                for p in paths:
                    self.assertFalse(p.startswith(work), (dst, p))


if __name__ == "__main__":
    unittest.main()
