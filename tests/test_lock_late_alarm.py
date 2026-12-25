"""A SIGALRM that arrives after the lock is taken must not break the cleanup (no BaseException escapes, the old handler comes back)."""
import os
import signal
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from noosforge_ci.bot import Locks


class LateAlarm(unittest.TestCase):
    def test_alarm_after_the_lock_is_taken_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            host = SimpleNamespace(lock_file=Path(d) / "heavy.lock", lock_wait=30)
            seen = []
            prev = signal.signal(signal.SIGALRM, lambda s, f: seen.append(s))
            try:
                real = signal.setitimer
                calls = []

                def setitimer(which, seconds, interval=0.0):
                    calls.append(seconds)
                    if seconds == 0 and len(calls) == 2:      # the cleanup's disarm: deliver an alarm right before it, as a late timer would
                        os.kill(os.getpid(), signal.SIGALRM)
                    return real(which, seconds, interval)

                signal.setitimer = setitimer
                try:
                    fh = Locks(host).acquire()                # must return the held lock, not raise
                finally:
                    signal.setitimer = real
                fh.close()
                self.assertIsNot(signal.getsignal(signal.SIGALRM), None)
                os.kill(os.getpid(), signal.SIGALRM)          # the previous handler is back in place
                self.assertEqual(seen, [signal.SIGALRM])
            finally:
                signal.signal(signal.SIGALRM, prev)
                signal.setitimer(signal.ITIMER_REAL, 0)


if __name__ == "__main__":
    unittest.main()
