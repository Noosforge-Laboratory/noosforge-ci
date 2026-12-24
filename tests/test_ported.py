"""Cases ported from the old noospire tools/local-ci test suite that still apply (state, logs, git isolation,
memory bounds, markers, cleanup, install script, unit file)."""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path

from tests.helpers import Base, REPO, git, ROOT
from noosforge_ci import bot as B, util, source, sandbox
from noosforge_ci.state import State
from noosforge_ci.source import Source, run_git
from noosforge_ci.sandbox import Sandbox
from noosforge_ci.runner import parse_pins
from noosforge_ci.config import Host, RepoCfg


class StateTests(Base):
    def test_roundtrip_and_attempts(self):
        p = self.host.paths(self.repo).state_file
        s = State(p)
        s.record("abc", "main", {"x/dash": ("success", "ok")})
        self.assertEqual(s.bump("zzz"), 1); self.assertEqual(s.bump("zzz"), 2)
        s2 = State(p)
        self.assertTrue(s2.done("abc")); self.assertFalse(s2.done("zzz"))
        self.assertEqual(s2.data["attempts"]["zzz"], 2)

    def test_corrupt_state_starts_empty(self):
        p = self.host.paths(self.repo).state_file
        p.parent.mkdir(parents=True); p.write_text("{not json")
        self.assertFalse(State(p).done("x"))
        p.write_text('{"checked": []}')                 # wrong type is ignored, not trusted
        self.assertEqual(State(p).data["checked"], {})

    def test_concurrent_writers_do_not_lose_entries(self):
        p = self.host.paths(self.repo).state_file
        code = ("import sys\nsys.path.insert(0, %r)\nfrom noosforge_ci.state import State\nfrom pathlib import Path\n"
                "st = State(Path(sys.argv[1]))\nfor i in range(40):\n    st.record(sys.argv[2] + str(i), 'pr', {})\n") % str(ROOT)
        ps = [subprocess.Popen([sys.executable, "-c", code, str(p), tag]) for tag in "abcd"]
        for q in ps: q.wait()
        self.assertEqual(len(State(p).data["checked"]), 160)

    def test_a_stale_copy_does_not_overwrite_newer_entries(self):
        p = self.host.paths(self.repo).state_file
        a, b = State(p), State(p)
        a.record("one", "pr", {}); b.record("two", "pr", {}); b.bump("three")
        d = State(p).data
        self.assertIn("one", d["checked"]); self.assertIn("two", d["checked"]); self.assertEqual(d["attempts"]["three"], 1)

    def test_a_leftover_marker_counts_as_an_attempt(self):
        p = self.host.paths(self.repo).state_file
        q = subprocess.Popen([sys.executable, "-c", "pass"]); q.wait()
        st = State(p)
        with st.txn():
            st.data["running"] = {"deadsha": {"kind": "pr-1", "pid": q.pid, "at": "x"}, "livesha": {"kind": "pr-2", "pid": os.getppid(), "at": "x"}}
        rb = self.rbot(); rb.recover_markers()
        st2 = State(p)
        self.assertEqual(st2.data["attempts"].get("deadsha"), 1)
        self.assertIn("livesha", st2.data["running"]); self.assertNotIn("deadsha", st2.data["running"])
        for _ in range(B.MAX_ATTEMPTS - 1):
            with State(p).txn() as s:
                s.data["running"]["deadsha"] = {"kind": "pr-1", "pid": q.pid, "at": "x"}
            rb = self.rbot(); rb.recover_markers()
        self.assertTrue(State(p).done("deadsha"))
        self.assertTrue([x for x in self.posts() if x["path"].endswith("deadsha") and x["state"] == "error"])

    def test_a_recycled_pid_is_not_taken_as_alive(self):
        p = self.host.paths(self.repo).state_file
        me = os.getpid()
        with State(p).txn() as st:
            st.data["running"] = {"recycled": {"kind": "pr-1", "pid": os.getppid(), "start": 1, "at": "x"},
                                  "alive": {"kind": "pr-2", "pid": os.getppid(), "start": util.proc_start(os.getppid()), "at": "x"}}
        got = State(p).recover()
        self.assertEqual([g[0] for g in got], ["recycled"])
        self.assertIn("alive", State(p).data["running"])
        State(p).mark_running("x", "pr-1")
        self.assertEqual(State(p).data["running"]["x"]["start"], util.proc_start(me))

    def test_the_marker_is_set_during_a_job_and_cleared_after(self):
        seen = {}
        orig = B.RepoBot.check_disk
        def spy(self_):
            seen["during"] = dict(State(self.host.paths(self.repo).state_file).data["running"])
            return orig(self_)
        B.RepoBot.check_disk = spy
        try:
            self.rbot().check("main")
        finally:
            B.RepoBot.check_disk = orig
        self.assertIn(self.main, seen["during"])
        self.assertEqual(State(self.host.paths(self.repo).state_file).data["running"], {})

    def test_three_failed_attempts_give_error(self):
        sha = self.pr_commit(53, {"src/a.py": "1"}); self.set_gh(main=self.main, prs=[(53, sha)])
        orig = Source.remove_worktree
        Source.remove_worktree = lambda s, h: (_ for _ in ()).throw(RuntimeError("stuck")) if h == sha else orig(s, h)
        try:
            for _ in range(B.MAX_ATTEMPTS):
                self.rbot().check("53")
        finally:
            Source.remove_worktree = orig
        self.assertTrue(State(self.host.paths(self.repo).state_file).done(sha))
        self.assertEqual([p["state"] for p in self.posts() if p["path"].endswith(sha)][-2:], ["error", "error"])

    def test_a_job_that_cannot_clean_up_does_not_block_the_next_pr(self):
        a = self.pr_commit(51, {"src/a.py": "1"}); b = self.pr_commit(52, {"src/b.py": "2"})
        self.set_gh(main=self.main, prs=[(51, a), (52, b)])
        orig = Source.remove_worktree
        def boom(s, h):
            if h == a:
                raise RuntimeError("cannot remove")
            return orig(s, h)
        Source.remove_worktree = boom
        try:
            self.bot().run_once()
        finally:
            Source.remove_worktree = orig
        st = State(self.host.paths(self.repo).state_file)
        self.assertEqual(st.data["attempts"].get(a), 1)
        self.assertTrue(st.done(b) and st.done(self.main))


class Sources(Base):
    def test_blob_refuses_symlinks_and_missing_files(self):
        pr = self.pr_commit(8, {"a.txt": "x"}, symlinks={"link.txt": "/etc/os-release"})
        src = Source(self.host, self.repo, self.host.paths(self.repo)); src.fetch([8])
        with self.assertRaises(ValueError):
            src.blob(pr, "link.txt")
        with self.assertRaises(FileNotFoundError):
            src.blob(pr, "nope.txt")
        self.assertEqual(src.blob(pr, "a.txt"), "x")

    def test_quote_in_a_pin_stays_inert(self):
        for bad in ("pytest==9.2.0\nfoo=='1'; touch /tmp/pwn\n", "pytest==9.2.0; id\n"):
            with self.assertRaises(ValueError):
                parse_pins(bad)
        self.assertEqual(parse_pins("-r requirements.txt\n# c\npytest==9.2.0  # x\niniconfig==2.3.1\n"), ["pytest==9.2.0", "iniconfig==2.3.1"])

    def test_is_regular_inside(self):
        root = self.tmp / "wt"; root.mkdir()
        (root / "f").write_text("x"); os.symlink("/etc/os-release", root / "l"); os.symlink(root / "f", root / "ok_link")
        self.assertTrue(util.is_regular_inside(root / "f", root))
        self.assertFalse(util.is_regular_inside(root / "l", root))
        self.assertFalse(util.is_regular_inside(root / "ok_link", root))
        self.assertFalse(util.is_regular_inside(Path("/etc/os-release"), root))

    def test_git_env_and_flags(self):
        captured = []
        orig = source.sh
        source.sh = lambda argv, **kw: captured.append((argv, kw.get("env"))) or subprocess.CompletedProcess(argv, 0, "", "")
        try:
            h = Host(); r = RepoCfg(name="a/b")
            run_git(h, r, ["status"], git_dir="/x")
            run_git(h, r, ["fetch", "u"], fetch=True); run_git(h, r, ["ls-tree", "x"])
        finally:
            source.sh = orig
        argv, env = captured[0]
        for need in ("core.hooksPath=/dev/null", "core.fsmonitor=false", "credential.helper="):
            self.assertIn(need, argv)
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/dev/null"); self.assertEqual(env["GIT_CONFIG_SYSTEM"], "/dev/null")
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1"); self.assertEqual(env["GIT_LFS_SKIP_SMUDGE"], "1")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        fetch_argv, _ = captured[1]; plain_argv, plain_env = captured[2]
        self.assertIn("protocol.file.allow=never", fetch_argv)
        self.assertTrue(any(a.startswith("credential.helper=!gh") for a in fetch_argv))
        self.assertFalse(any(a.startswith("credential.helper=!") for a in plain_argv))
        self.assertEqual(plain_env["HOME"], "/nonexistent")

    def test_run_git_is_the_only_way_to_git(self):
        n = 0
        for f in (ROOT / "noosforge_ci").glob("*.py"):
            t = f.read_text()
            n += len(re.findall(r"cfg\.git\b", t))
            self.assertNotRegex(t, r'\[\s*"git"')
        self.assertEqual(n, 1)

    def test_worktrees_are_per_repo_and_the_old_bots_dirs_are_untouched(self):
        self.bot().run_once()
        self.assertTrue(str(self.host.paths(self.repo).root).startswith(str(self.tmp / "data" / "repos")))
        from noosforge_ci.config import FORBIDDEN_DIRS
        for d in FORBIDDEN_DIRS:
            self.assertNotIn(str(d), json.dumps(self.docker_calls()))


class GitIsolation(Base):
    """Every host-side git call is isolated from user/system config (git-lfs filters, credential store, hooks)."""
    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"; self.home.mkdir()
        self.marker = self.tmp / "smudged"
        sc = self.tmp / "smudge.sh"; sc.write_text(f"#!/bin/sh\ntouch {self.marker}\ncat\n"); sc.chmod(0o755)
        (self.home / ".gitconfig").write_text(f'[filter "lfs"]\n\tsmudge = {sc}\n\tclean = cat\n\trequired = true\n[credential]\n\thelper = store\n')
        os.environ["HOME"] = str(self.home); os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        import socket as _s, threading as _t
        self.srv = _s.socket(); self.srv.bind(("127.0.0.1", 0)); self.srv.listen(5); self.srv.settimeout(0.3)
        self.hits = []; self.stop_srv = False
        def accept():
            while not self.stop_srv:
                try:
                    c, _ = self.srv.accept(); self.hits.append(1); c.close()
                except OSError:
                    pass
        _t.Thread(target=accept, daemon=True).start()

    def tearDown(self):
        self.stop_srv = True; self.srv.close()
        super().tearDown()

    def lfs_pr(self):
        port = self.srv.getsockname()[1]
        return self.pr_commit(41, {".gitattributes": "* filter=lfs diff=lfs merge=lfs -text\n",
                                   ".lfsconfig": f"[lfs]\n\turl = http://127.0.0.1:{port}/lfs\n",
                                   "big.bin": "version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + "\nsize 5\n"})

    def test_lfs_pointer_checks_out_as_plain_content_and_nothing_is_contacted(self):
        pr = self.lfs_pr()
        src = Source(self.host, self.repo, self.host.paths(self.repo)); src.fetch([41])
        wt = src.add_worktree(pr)
        try:
            self.assertIn("git-lfs.github.com/spec/v1", (wt / "big.bin").read_text())
        finally:
            src.remove_worktree(pr)
        self.assertFalse(self.marker.exists(), "the user's lfs filter ran on the host")
        time.sleep(0.5)
        self.assertEqual(self.hits, [], "the host contacted the PR's lfs url")

    def test_control_the_unisolated_checkout_would_run_the_filter(self):
        pr = self.lfs_pr()
        src = Source(self.host, self.repo, self.host.paths(self.repo)); src.fetch([41])
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1"}
        subprocess.run(["git", "--git-dir", str(self.host.paths(self.repo).mirror), "worktree", "add", "-q", "--detach", str(self.tmp / "ctl"), pr],
                       env=env, capture_output=True, text=True)
        self.assertTrue(self.marker.exists(), "control failed: the test would not detect the problem")

    def test_a_full_job_on_an_lfs_pr_stays_quiet(self):
        pr = self.lfs_pr(); self.set_gh(main=self.main, prs=[(41, pr)])
        self.rbot().check("41")
        time.sleep(0.4)
        self.assertFalse(self.marker.exists()); self.assertEqual(self.hits, [])


class Bounded(Base):
    def test_an_endless_line_keeps_memory_bounded(self):
        code = r"""
import os, sys, threading, resource
sys.path.insert(0, %r)
from noosforge_ci import util as L
r, w = os.pipe()
def writer():
    chunk = b"x" * (1 << 20)
    for _ in range(50): os.write(w, chunk)
    os.write(w, b"\nafter\n"); os.close(w)
threading.Thread(target=writer, daemon=True).start()
lines = list(L.iter_capped_lines(r))
print(len(lines), len(lines[0]), lines[1], resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)
""" % str(ROOT)
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120).stdout.split()
        self.assertEqual(out[0], "2"); self.assertLess(int(out[1]), 70_000); self.assertEqual(out[2], "after")
        self.assertLess(int(out[-1]), 120, f"max RSS {out[-1]} MB")

    def test_pump_in_run_step_uses_the_capped_reader(self):
        code = r"""
import subprocess, sys, resource
sys.path.insert(0, %r)
from noosforge_ci.sandbox import Sandbox
from noosforge_ci.util import TailBuffer
from noosforge_ci.config import Host
n = [0]
sb = Sandbox(Host(), "t", lambda s: n.__setitem__(0, max(n[0], len(s))))
child = "import sys\nc=b'x'*(1<<20)\nfor _ in range(300): sys.stdout.buffer.write(c); sys.stdout.buffer.flush()\nsys.stdout.buffer.write(b'\\nend\\n')"
p = subprocess.Popen([sys.executable, "-c", child], stdout=subprocess.PIPE, bufsize=0)
buf = TailBuffer()
sb.pump(p.stdout, buf); p.wait()
print(n[0], resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024, len(buf.text()))
""" % str(ROOT)
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300)
        out = r.stdout.split()
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        self.assertLess(int(out[0]), 70_000); self.assertLess(int(out[1]), 120, f"max RSS {out[1]} MB"); self.assertLess(int(out[2]), 200_000)

    def test_lines_and_bad_bytes(self):
        r, w = os.pipe(); os.write(w, b"a\nb\xff\n\nlast"); os.close(w)
        self.assertEqual(list(util.iter_capped_lines(r)), ["a", "b\ufffd", "", "last"])

    def test_capped_log_keeps_the_tail(self):
        lf = util.CappedLog(self.tmp / "x.log", cap=2000)
        for i in range(500):
            lf.write(f"line {i:04d} " + "x" * 20)
        lf.close()
        data = (self.tmp / "x.log").read_text()
        self.assertLess(len(data), 2200); self.assertIn("line 0499", data); self.assertNotIn("line 0000", data)
        self.assertIn("log capped", data)

    def test_tail_buffer(self):
        b = util.TailBuffer(cap=100)
        for i in range(100):
            b.add(f"{i:03d}-" + "y" * 16 + "\n")
        self.assertLessEqual(b.size, 100 + 20); self.assertIn("099-", b.text()); self.assertNotIn("000-", b.text())

    def test_removable_even_with_000_directories(self):
        d = self.tmp / "tree"; (d / "a/b").mkdir(parents=True)
        (d / "a/b/f").write_text("x"); os.chmod(d / "a/b", 0); os.chmod(d / "a", 0o500)
        util.make_removable(d); shutil.rmtree(d)
        self.assertFalse(d.exists())

    def test_a_deep_tree_is_removed_without_raising(self):
        root = str(self.tmp / "deep"); os.mkdir(root)
        fd = os.open(root, os.O_RDONLY)
        for _ in range(1500):
            os.mkdir("d", dir_fd=fd); nfd = os.open("d", os.O_RDONLY, dir_fd=fd); os.close(fd); fd = nfd
        os.close(fd)
        util.remove_tree(root)
        self.assertFalse(os.path.lexists(root))

    def test_a_start_path_that_is_a_link_is_only_unlinked(self):
        target = self.tmp / "host"; target.mkdir(); (target / "f").write_text("x"); os.chmod(target, 0o500)
        link = self.tmp / "startlink"; os.symlink(target, link)
        try:
            util.make_removable(link)
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o500)
            util.remove_tree(link)
            self.assertFalse(os.path.lexists(link)); self.assertTrue((target / "f").exists())
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o500)
        finally:
            os.chmod(target, 0o700)

    def test_docker_rm_has_a_timeout(self):
        self.scenario(hang_rm=3)
        sb = Sandbox(self.host, "t", lambda s: None)
        t0 = time.time()
        r = sb.docker("rm", "-f", "x", check=False, timeout=1)
        self.assertEqual(r.returncode, 124); self.assertLess(time.time() - t0, 2.5)
        self.assertIn("timeout=30", (ROOT / "noosforge_ci/sandbox.py").read_text().replace(" ", ""))

    def test_startup_cleanup_removes_labelled_leftovers(self):
        self.scenario(stale_ids="abc123\ndef456")
        self.bot().startup_cleanup()
        rms = [c for c in self.docker_calls() if c[:2] == ["rm", "-f"]]
        self.assertTrue(any("abc123" in c and "def456" in c for c in rms))
        ps = [c for c in self.docker_calls() if c[:1] == ["ps"]][0]
        self.assertIn(f"label={sandbox.LABEL}", ps)
        self.assertNotIn("noospire-local-ci", " ".join(ps))           # never touches the old bot's containers

    def test_docker_context_default_is_used(self):
        raw = (self.d / "docker.jsonl")
        self.bot().run_once()
        self.assertTrue(raw.exists())
        self.assertEqual(self.host.docker[:2], ["docker", "--context"])


class Files(unittest.TestCase):
    def test_unit_file(self):
        u = (ROOT / "deploy/noosforge-ci.service").read_text()
        self.assertNotIn("After=", u); self.assertIn("Environment=PATH=", u); self.assertIn("MemoryMax=", u)
        exe = [l for l in u.splitlines() if l.startswith("ExecStart=")][0]
        self.assertIn(".local/share/noosforge-ci/bin/", exe)
        self.assertNotIn("WantedBy=multi-user", u)
        self.assertNotIn("noospire", exe)

    def test_install_script_only_copies(self):
        t = (ROOT / "install.sh").read_text()
        self.assertNotIn("systemctl", t.replace("(your decision)", "")); self.assertNotIn("crontab", t)
        self.assertNotIn("noospire", t.replace("noospire-local-ci", ""))

    def test_install_script_refuses_dirty_or_stale_checkouts(self):
        import tempfile
        tmp = Path(tempfile.mkdtemp(prefix="nfci-inst-"))
        try:
            bare = tmp / "bare.git"; subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
            work = tmp / "clone"; subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True, capture_output=True)
            (work / "noosforge_ci/data").mkdir(parents=True)
            for f in (ROOT / "noosforge_ci").glob("*.py"):
                shutil.copy(f, work / "noosforge_ci" / f.name)
            for f in ("egress.sh", "python3.sh"):
                shutil.copy(ROOT / "noosforge_ci/data" / f, work / "noosforge_ci/data" / f)
            for f in ("install.sh", "noosforge-ci"):
                shutil.copy(ROOT / f, work / f)
            git("checkout", "-q", "-b", "main", cwd=work); git("add", "-A", cwd=work); git("commit", "-q", "-m", "x", cwd=work); git("push", "-q", "origin", "main", cwd=work)
            home = tmp / "ih"; home.mkdir(); env = {**os.environ, "HOME": str(home)}
            run = lambda: subprocess.run(["sh", str(work / "install.sh")], env=env, capture_output=True, text=True)
            (work / "noosforge-ci").write_text("# dirty\n")
            r = run(); self.assertNotEqual(r.returncode, 0); self.assertIn("uncommitted", r.stderr)
            git("commit", "-q", "-am", "local only", cwd=work)
            r = run(); self.assertNotEqual(r.returncode, 0); self.assertIn("not origin/main", r.stderr)
            self.assertFalse((home / ".local/share/noosforge-ci/bin/noosforge-ci").exists())
            git("push", "-q", "origin", "main", cwd=work)
            r = run(); self.assertEqual(r.returncode, 0, r.stderr)
            b = home / ".local/share/noosforge-ci/bin"
            self.assertTrue((b / "noosforge-ci").exists() and (b / "noosforge_ci/cli.py").exists() and (b / "noosforge_ci/data/egress.sh").exists())
            self.assertFalse((home / ".config").exists())              # no config created, nothing enabled
            self.assertFalse((home / ".local/share/noospire").exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class Logs(Base):
    def test_old_logs_and_plans_pruned(self):
        paths = self.host.paths(self.repo)
        paths.log_dir.mkdir(parents=True); paths.plan_dir.mkdir(parents=True)
        old, new, oldp = paths.log_dir / "old.log", paths.log_dir / "new.log", paths.plan_dir / "old.json"
        for f in (old, new, oldp):
            f.write_text("x")
        for f in (old, oldp):
            os.utime(f, (1_000_000, 1_000_000))
        self.rbot().prune_logs()
        self.assertFalse(old.exists() or oldp.exists()); self.assertTrue(new.exists())


if __name__ == "__main__":
    unittest.main()
