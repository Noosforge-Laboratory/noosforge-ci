"""Small shared helpers: subprocess wrapper, capped logs, safe tree removal, test-count parsing."""
from __future__ import annotations

import contextlib
import functools
import hashlib
import os
import re
import shutil
import stat
import subprocess
import time
from collections import deque
from pathlib import Path

from .redact import redact

LOG_CAP = 2 * 1024 * 1024       # per log file and per in-memory step output; the tail is kept


def sh(cmd, *, cwd=None, env=None, timeout=None, check=True, input=None):
    r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, errors="replace", timeout=timeout, input=input)
    if check and r.returncode != 0:
        raise RuntimeError(redact(f"{' '.join(map(str, cmd[:4]))} failed ({r.returncode}): {(r.stderr or r.stdout).strip()[:300]}"))
    return r

def now(): return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def ago(seconds) -> str:
    m = int(seconds // 60)
    return f"{m // 60}h {m % 60}min" if m >= 60 else f"{m}min" if m else "less than 1min"


@functools.cache
def code_id() -> str:
    """The id of the bot's own code: another version may run a job in another way."""
    here, h = Path(__file__).resolve().parent, hashlib.sha256()
    for f in sorted(p for p in here.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        h.update(f"{f.relative_to(here)}\0{f.stat().st_size}\0".encode() + f.read_bytes())
    return h.hexdigest()


def is_regular_inside(path: Path, root: Path) -> bool:
    """Second guard: a regular file (not a symlink, device, ...) that resolves inside `root`."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False
        return Path(os.path.realpath(path)).is_relative_to(Path(os.path.realpath(root)))
    except OSError:
        return False


def make_removable(path):
    """chmod -R u+rwx (job-made 000 directories would otherwise survive removal). The external chmod walks with
    fts, so a very deep tree cannot hit Python's recursion limit or PATH_MAX."""
    if os.path.islink(path):          # GNU chmod -R follows a command-line link: never start from one
        return
    try:
        subprocess.run(["chmod", "-R", "u+rwx", "--", str(path)], capture_output=True, timeout=180)
    except Exception:
        pass


def remove_tree(path):
    """Remove a job tree whatever it contains; never raises."""
    if not os.path.lexists(path):
        return
    if os.path.islink(path):
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    make_removable(path)
    try:
        shutil.rmtree(path)
    except Exception:
        try:
            subprocess.run(["rm", "-rf", "--", str(path)], capture_output=True, timeout=300)   # iterative, fd based
        except Exception:
            pass

def iter_capped_lines(fd, line_cap=64 * 1024, chunk=65536):
    """Yield decoded lines read from a file descriptor. A line longer than `line_cap` is cut there (the rest of
    it is read and dropped), so one endless line cannot grow memory."""
    pending = bytearray()
    skipping = False
    while True:
        data = os.read(fd, chunk)
        if not data:
            break
        start = 0
        while True:
            nl = data.find(b"\n", start)
            piece = data[start:] if nl < 0 else data[start:nl]
            if not skipping:
                room = line_cap - len(pending)
                pending += piece[:room]
                if len(piece) > room:
                    skipping = True
            if nl < 0:
                break
            line = bytes(pending)
            yield line.decode("utf-8", "replace") + (" [line cut]" if skipping else "")
            pending.clear(); skipping = False
            start = nl + 1
    if pending or skipping:
        yield bytes(pending).decode("utf-8", "replace") + (" [line cut]" if skipping else "")


class CappedLog:
    """Line log file that never grows past `cap` bytes (the tail is kept). Every line is redacted first."""
    def __init__(self, path: Path, cap=LOG_CAP):
        self.path, self.cap = path, cap
        self.f = open(path, "a", buffering=1)
        self.size = path.stat().st_size

    def write(self, line):
        data = redact(line) + "\n"
        self.f.write(data); self.size += len(data.encode("utf-8", "replace"))
        if self.size > self.cap:
            self.f.flush()
            with open(self.path, "rb") as r:
                r.seek(max(0, self.size - self.cap // 2)); tail = r.read()
            self.f.close()
            with open(self.path, "wb") as w:
                w.write(b"[... earlier output dropped, log capped ...]\n" + tail)
            self.f = open(self.path, "a", buffering=1)
            self.size = self.path.stat().st_size

    def close(self):
        self.f.close()


class TailBuffer:
    """Keeps only the last `cap` bytes of lines in memory."""
    def __init__(self, cap=LOG_CAP):
        self.cap, self.lines, self.size = cap, deque(), 0

    def add(self, line):
        self.lines.append(line); self.size += len(line)
        while self.size > self.cap and len(self.lines) > 1:
            self.size -= len(self.lines.popleft())

    def text(self):
        return "".join(self.lines)


def trim(s, n=140):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"

def count_summary(output: str) -> str:
    """Pull test counts out of vitest or pytest output."""
    m = re.findall(r"Tests\s+(?:(\d+) failed \| )?(\d+) passed", output)
    if m:
        f, p = m[-1]
        return f"{p} passed" + (f", {f} failed" if f else "")
    m = re.findall(r"^=*\s*(?:(\d+) failed,? )?(?:(\d+) passed)?.* in [\d.]+s", output, re.M)
    if m:
        f, p = m[-1]
        return ", ".join(x for x in ((p + " passed") if p else "", (f + " failed") if f else "") if x)
    return ""


# ------------------------------------------------------------------ state

def proc_start(pid):
    """Start time of a process (clock ticks since boot, /proc/<pid>/stat field 22), or None."""
    try:
        txt = Path(f"/proc/{pid}/stat").read_text()
        return int(txt[txt.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None

