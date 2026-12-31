"""Per-repo state file (JSON). Every change is reload -> change -> write under an exclusive file lock, so a manual
`check` beside the service cannot overwrite the other's entries with a stale copy."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from pathlib import Path

from .util import now, proc_start

DEFAULTS = {"checked": {}, "attempts": {}, "running": {}, "queued": [], "checkruns": {}, "comments": {}, "last_release": {}, "last_main": "",
            "verdicts": {}, "told": {}, "scheduled": {}, "passed": {}}


def _fresh():
    return json.loads(json.dumps(DEFAULTS))


class State:
    def __init__(self, path: Path):
        self.path = path
        self.data = _fresh()
        self.load()

    def load(self):
        self.data = _fresh()
        try:
            loaded = json.loads(self.path.read_text())
            if isinstance(loaded, dict):
                for k, v in loaded.items():
                    if k in DEFAULTS and type(v) is type(DEFAULTS[k]):
                        self.data[k] = v
        except (OSError, ValueError):
            pass

    @contextlib.contextmanager
    def txn(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.load()
            yield self
            self._write()

    def _write(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        os.replace(tmp, self.path)

    def done(self, sha): return sha in self.data["checked"]

    def record(self, sha, kind, results, extra=None):
        with self.txn():
            old = self.data["checked"].get(sha)
            if kind == "schedule" and old:             # a scheduled run adds to what the commit's own check found
                self.data["checked"][sha] = {**old, "at": now(), "results": {**old["results"], **results}}
            else:
                self.data["checked"][sha] = {"kind": kind, "at": now(), "results": results, **(extra or {})}
            self.data["attempts"].pop(sha, None)
            if kind == "main" and results and not any(r[0] == "error" for r in results.values()):
                self.data["last_main"] = sha           # the base for the next main range (docs-only decisions)
            for k in [k for k in self.data["checkruns"] if k.startswith(sha + "|")]:
                self.data["checkruns"].pop(k, None)

    def remember_pass(self, key, sha, desc, keep):
        """A job that passed, under the key of everything that decides its result (see RepoBot.pass_key). `keep`: seconds."""
        with self.txn():
            t = time.time()
            old = self.data["passed"]
            self.data["passed"] = {k: v for k, v in old.items() if isinstance(v, dict) and 0 <= t - v.get("t", 0) <= keep}
            self.data["passed"][key] = {"sha": sha, "t": t, "desc": desc}

    def set_queue(self, items):
        with self.txn():
            self.data["queued"] = [{"sha": s, "kind": k} for s, k in items]

    def mark_running(self, sha, kind):
        with self.txn():
            self.data["running"][sha] = {"kind": kind, "pid": os.getpid(), "start": proc_start(os.getpid()), "at": now()}

    def clear_running(self, sha):
        with self.txn():
            self.data["running"].pop(sha, None)

    def set_map(self, table, key, value):
        with self.txn():
            if value is None:
                self.data[table].pop(key, None)
            else:
                self.data[table][key] = value

    def drop_closed(self, open_prs):
        """Forget what was told about PRs that are no longer open."""
        def closed(target): return target.startswith("pr-") and target not in open_prs
        if any(closed(t) for t in self.data["verdicts"]):
            with self.txn():
                self.data["verdicts"] = {t: v for t, v in self.data["verdicts"].items() if not closed(t)}
                self.data["told"] = {k: v for k, v in self.data["told"].items() if not closed(k.split("|", 1)[1])}

    def recover(self):
        """Markers left by a bot that died mid-job (its pid is gone, or was recycled) count as one failed attempt each,
        so a job that kills the bot (OOM, crash) cannot cause an endless restart loop. Returns [(sha, kind, attempts)]."""
        out = []
        with self.txn():
            for sha, v in list(self.data["running"].items()):
                pid = v.get("pid")
                if pid and pid != os.getpid():
                    started = proc_start(pid)
                    if started is not None and (v.get("start") is None or v.get("start") == started):
                        continue                 # that bot is still alive
                self.data["running"].pop(sha, None)
                out.append((sha, v.get("kind", "sha"), self._bump(sha)))
        return out

    def _bump(self, sha):
        self.data["attempts"][sha] = self.data["attempts"].get(sha, 0) + 1
        return self.data["attempts"][sha]

    def bump(self, sha):
        with self.txn():
            return self._bump(sha)
