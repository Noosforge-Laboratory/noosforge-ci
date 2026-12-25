"""Fair heavy-lock wait, non-blocking startup cleanup, per-job cleanup under the lock.
Every lock here is a temp file; the real heavy lock path is never used. No Docker: the docker CLI is the stub."""
from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.helpers import B, Base
from noosforge_ci.config import Host
from noosforge_ci.sandbox import InfraError

HOLDER = ("import fcntl,sys,time\nf=open(sys.argv[1],'a');fcntl.flock(f,fcntl.LOCK_EX);print('held',flush=True)\n"
          "time.sleep(float(sys.argv[2]))\n")


def start_holder(path, secs):
    p = subprocess.Popen([sys.executable, "-c", HOLDER, str(path), str(secs)], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "held"
    return p


class LockWait(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nfci-lock-"))
        self.lock = self.tmp / "heavy.lock"
        self.host = Host(lock_file=self.lock, lock_wait=5)
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            p.kill(); p.wait(); p.stdout.close()
        import shutil; shutil.rmtree(self.tmp, ignore_errors=True)

    def holder(self, secs):
        p = start_holder(self.lock, secs); self.procs.append(p); return p

    def assertClean(self, old_handler):
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        self.assertIs(signal.getsignal(signal.SIGALRM), old_handler)

    def test_gets_the_lock_soon_after_release(self):
        self.holder(1.0)
        old = signal.getsignal(signal.SIGALRM)
        t0 = time.time()
        fh = B.Locks(self.host).acquire()
        dt = time.time() - t0
        try:
            self.assertGreater(dt, 0.5); self.assertLess(dt, 2.0)
            self.assertIsNone(B.Locks(self.host).try_acquire())      # held until close()
        finally:
            fh.close()
        self.assertClean(old)
        again = B.Locks(self.host).try_acquire(); self.assertIsNotNone(again); again.close()

    def test_times_out_close_to_the_deadline(self):
        self.holder(3.0)
        self.host.lock_wait = 1
        old = signal.getsignal(signal.SIGALRM)
        t0 = time.time()
        with self.assertRaisesRegex(InfraError, "heavy lock busy for too long"):
            B.Locks(self.host).acquire()
        dt = time.time() - t0
        self.assertGreater(dt, 0.9); self.assertLess(dt, 1.8)
        self.assertClean(old)

    def test_previous_handler_and_timer_are_restored(self):
        marker = lambda s, f: None
        prev = signal.signal(signal.SIGALRM, marker)
        try:
            fh = B.Locks(self.host).acquire(); fh.close()          # success path, free lock
            self.assertClean(marker)
            self.holder(2.0); self.host.lock_wait = 1
            with self.assertRaises(InfraError):
                B.Locks(self.host).acquire()
            self.assertClean(marker)
        finally:
            signal.signal(signal.SIGALRM, prev)

    def test_off_the_main_thread_it_still_polls(self):
        import threading
        self.holder(0.6)
        res = {}
        def run():
            try:
                res["fh"] = B.Locks(self.host).acquire()
            except BaseException as e:
                res["err"] = e
        t = threading.Thread(target=run); t.start(); t.join(5)
        self.assertNotIn("err", res); res["fh"].close()


class Cleanup(Base):
    def test_startup_cleanup_returns_at_once_when_the_lock_is_busy(self):
        fh = open(self.host.lock_file, "a"); fcntl.flock(fh, fcntl.LOCK_EX)
        self.host.lock_wait = 30                        # would hang the test if it waited
        try:
            t0 = time.time()
            self.bot().startup_cleanup()
            self.assertLess(time.time() - t0, 1.0)
        finally:
            fh.close()
        self.assertFalse([c for c in self.docker_calls() if c[:1] in (["ps"], ["rm"])])
        # free: it cleans up, only containers carrying the bot's own label
        self.scenario(stale_ids="abc123")
        self.bot().startup_cleanup()
        calls = self.docker_calls()
        self.assertIn(["ps", "-aq", "--filter", "label=noosforge-ci=1"], calls)
        self.assertIn(["rm", "-f", "abc123"], calls)

    def test_each_job_cleans_up_under_its_own_lock(self):
        seen = []
        orig = B.Sandbox.cleanup_stale
        def spy(sb):
            probe = open(self.host.lock_file, "a")
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB); seen.append("free")
            except OSError:
                seen.append("held")
            finally:
                probe.close()
            return orig(sb)
        B.Sandbox.cleanup_stale = spy
        try:
            sha = self.commit("work", {"app.txt": "2"})
            self.advance_main({"app.txt": "3"})
            self.scenario(stale_ids="dead1")
            self.bot().run_once()
        finally:
            B.Sandbox.cleanup_stale = orig
        self.assertTrue(seen, "the job ran no cleanup")
        self.assertEqual(seen[0], "held")               # the very first cleanup of the job already holds the lock
        self.assertNotIn("free", seen)
        self.assertIn(["rm", "-f", "dead1"], self.docker_calls())


if __name__ == "__main__":
    unittest.main()
