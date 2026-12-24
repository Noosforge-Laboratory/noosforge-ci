"""Run-time guards: never run beside the old noospire bot, never run two instances on one data directory."""
from __future__ import annotations

import fcntl
import os
import subprocess
from pathlib import Path

OLD_UNIT = "noospire-local-ci.service"
OLD_SCRIPT = "local_ci.py"
PROC_ROOT = Path("/proc")          # tests point this at a fake tree; there is deliberately no config switch
CUTOVER = "docs/CUTOVER.md"


class Refused(RuntimeError):
    pass


def old_bot_running():
    """Reason string when the old noospire bot looks alive, else None. Two independent probes."""
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", "--quiet", OLD_UNIT], capture_output=True, timeout=15)
        if r.returncode == 0:
            return f"{OLD_UNIT} is active"
    except (OSError, subprocess.SubprocessError):
        pass                        # no such tool here: the process scan below still runs
    me = str(os.getpid())
    try:
        entries = list(PROC_ROOT.iterdir())
    except OSError:
        return None
    for e in entries:
        if not e.name.isdigit() or e.name == me:
            continue
        try:
            cmd = (e / "cmdline").read_bytes()
        except OSError:
            continue
        if OLD_SCRIPT.encode() in cmd:
            return f"a process is running {OLD_SCRIPT} (pid {e.name})"
    return None


def require_old_bot_stopped():
    why = old_bot_running()
    if why:
        raise Refused(f"refusing to run: the old noospire bot is running ({why}). Stop it first; see {CUTOVER}.")


def acquire_instance(data_dir: Path):
    """Exclusive flock on a file in data_dir, held for the life of the process. A second instance is refused."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    fh = open(data_dir / "instance.lock", "a")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise Refused(f"refusing to run: another noosforge-ci instance is using {data_dir}. Stop it first (see {CUTOVER}).")
    return fh
