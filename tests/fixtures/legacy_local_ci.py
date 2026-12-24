#!/usr/bin/env python3
"""Local CI bot for Noosforge-Laboratory/noospire (Python 3 standard library + the logged-in `gh` CLI).

It polls open PRs and the head of main, runs the same checks as .github/workflows/ci.yml (plus the
runner test suite) inside locked-down Docker containers, and posts commit statuses
`local-ci/dash` and `local-ci/runner`. See README.md. Nothing here touches the live app checkout.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import fnmatch
import json
import os
import re
import ipaddress
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = Path(os.environ.get("HOME", "/home/nhut-nguyen"))

CONTEXTS = ("local-ci/dash", "local-ci/runner")
# Images are pinned by digest. Update deliberately (see README).
NODE_IMAGE = "node@sha256:94e2ee3f505eff24c7ce2b866a6df9285f9652c42c9beefd1070ec3effc13e1f"  # node:24-bookworm
PYTHON_IMAGE = "python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"  # python:3.12-slim-bookworm
# alpine + nftables, built from runner/egress/Dockerfile (same image the live app's egress sidecar uses).
EGRESS_IMAGE = "sha256:37d43be9e7e4863e6b0966e07df723b69c956fea985d258f0c38b00707e53324"
LABEL = "noospire-local-ci=1"
STEP_TIMEOUT = 45 * 60
MAX_ATTEMPTS = 3
LOG_CAP = 2 * 1024 * 1024       # per log file and per in-memory step output; the tail is kept
REGISTRY_HOSTS = ("registry.npmjs.org", "pypi.org", "files.pythonhosted.org")
TRUSTED_ASSOCIATIONS = ("OWNER", "MEMBER")
CI_CONFIG_PATHS = (".github/workflows/ci.yml",)
PIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9,._-]+\])?==[A-Za-z0-9][A-Za-z0-9._!+-]*")
INSTALL_RE = re.compile(r"npm ci(?: --[a-z][a-z-]*)*")   # the only dash step that gets network (whole line, no shell syntax)


@dataclass
class Config:
    repo: str = "Noosforge-Laboratory/noospire"
    gh: list = field(default_factory=lambda: ["gh"])
    docker: list = field(default_factory=lambda: ["docker", "--context", "default"])
    git: str = "git"
    data_dir: Path = HOME / ".local/share/noospire/local-ci"
    cache_dir: Path = HOME / ".cache/noospire-ci"
    lock_file: Path = Path("/home/nhut-nguyen/.cache/tmp/noospire-heavy.lock")
    lock_wait: int = int(os.environ.get("NOOSPIRE_CI_LOCK_WAIT", "3600"))
    tmpdir: str = "/home/nhut-nguyen/.cache/tmp"
    fetch_url: str | None = None  # default https://github.com/<repo>.git
    node_image: str = NODE_IMAGE
    python_image: str = PYTHON_IMAGE
    egress_image: str = EGRESS_IMAGE
    egress_script: Path = HERE / "egress.sh"
    interval: int = 120
    log_days: int = 14
    memory: str = "2560m"
    cpus: str = "2"
    pids: int = 2048
    bridge_probe: str = "172.17.0.1:22"
    job_timeout: int = 90 * 60            # whole job, lock wait excluded
    allow_authors: tuple = ("dependabot[bot]",)   # besides OWNER/MEMBER; PRs from forks are never run
    min_free_gb: float = 8.0              # refuse to start below this on the work dir's filesystem
    kill_free_gb: float = 5.0             # kill the running job below this
    min_free_inodes: int = 200_000
    kill_free_inodes: int = 100_000
    sample_interval: float = 2.0          # disk/inode check; docker stats (memory) every 15th sample
    inodes_free: object = None            # callable(path) -> free inodes; default statvfs f_favail
    git_helper: str = "!gh auth git-credential"
    mem_need_mb: int = 1200
    mem_wait_max: int = 1200
    mem_poll: float = 60.0
    disk_free: object = None              # callable(path) -> bytes free; default shutil.disk_usage
    mem_available: object = None          # callable() -> MiB; default /proc/meminfo
    resolver: object = None               # callable(host) -> [ipv4 str]; default socket.getaddrinfo (host side)

    def free_bytes(self, path):
        if self.disk_free:
            return self.disk_free(path)
        v = os.statvfs(path)
        return v.f_bavail * v.f_frsize

    def stat_path(self):
        p = self.work_dir
        while not p.exists() and p != p.parent:
            p = p.parent
        return p

    def free_inodes(self, path):
        if self.inodes_free:
            return self.inodes_free(path)
        return os.statvfs(path).f_favail

    def mem_avail_mb(self):
        if self.mem_available:
            return self.mem_available()
        try:
            return next(int(l.split()[1]) // 1024 for l in open("/proc/meminfo") if l.startswith("MemAvailable"))
        except (OSError, StopIteration, ValueError):
            return None

    def resolve(self, host):
        if self.resolver:
            return list(self.resolver(host))
        out = []
        for ai in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM):
            if ai[4][0] not in out:
                out.append(ai[4][0])
        return out

    @property
    def state_file(self): return self.data_dir / "state.json"
    @property
    def log_dir(self): return self.data_dir / "logs"
    @property
    def mirror(self): return self.cache_dir / "mirror.git"
    @property
    def work_dir(self): return self.cache_dir / "work"


# ------------------------------------------------------------------ small helpers

def sh(cmd, *, cwd=None, env=None, timeout=None, check=True, input=None):
    r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, errors="replace", timeout=timeout, input=input)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(map(str, cmd[:4]))} failed ({r.returncode}): {(r.stderr or r.stdout).strip()[:300]}")
    return r


def host_env(cfg: Config):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "XDG_CONFIG_HOME", "USER", "LANG", "GH_CONFIG_DIR", "GH_HOST")}
    env["TMPDIR"] = cfg.tmpdir
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def now(): return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def matches_docs(path: str) -> bool:
    """Skip rule (same as paths-ignore in ci.yml): under docs/, or a root-level *.md. Nothing else, so
    runner/lab/** and any other .md that tests read always get a full run."""
    return path.startswith("docs/") or ("/" not in path and path.endswith(".md"))


def is_docs_only(files) -> bool:
    files = [f for f in files if f]
    return bool(files) and all(matches_docs(f) for f in files)


def parse_ci_steps(text: str, job: str = "dash"):
    """Minimal parser for .github/workflows/ci.yml: returns (working_directory, [run commands]) of `job`."""
    lines = text.splitlines()
    in_jobs = in_job = in_steps = False
    workdir, steps = ".", []
    for ln in lines:
        if re.match(r"^jobs:\s*$", ln):
            in_jobs = True; continue
        if not in_jobs:
            continue
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", ln)
        if m:
            in_job, in_steps = (m.group(1) == job), False; continue
        if not in_job:
            continue
        m = re.match(r"^\s+working-directory:\s*(\S+)", ln)
        if m and not in_steps:
            workdir = m.group(1)
        if re.match(r"^    steps:\s*$", ln):
            in_steps = True; continue
        if in_steps:
            m = re.match(r"^      - run:\s*(.+?)\s*$", ln)
            if m:
                steps.append(m.group(1).strip("'\""))
    return workdir, steps


def needs_network(cmd: str) -> bool:
    return INSTALL_RE.fullmatch(cmd) is not None


def parse_pins(text: str):
    """Pins from backend/requirements-dev.txt: strictly `name==version` lines; `-r ...` and comments are skipped;
    anything else is refused (never reaches a shell)."""
    pins = []
    for ln in text.splitlines():
        ln = ln.split(" #")[0].strip()
        if not ln or ln.startswith(("#", "-")):
            continue
        if not PIN_RE.fullmatch(ln):
            raise ValueError(f"unsupported requirement line: {trim(ln, 60)!r}")
        pins.append(ln)
    return pins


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
    """Line log file that never grows past `cap` bytes: when it does, only the tail is kept."""
    def __init__(self, path: Path, cap=LOG_CAP):
        self.path, self.cap = path, cap
        self.f = open(path, "a", buffering=1)
        self.size = path.stat().st_size

    def write(self, line):
        data = line + "\n"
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


SENSITIVE_PATTERNS = ("package.json", "package-lock.json", "vitest*.config.*", "tsconfig*.json")


def change_note(files, kind) -> str:
    """Flag for the status: a PR can still alter what its own checks do (scripts, test configs, tests)."""
    parts = []
    if kind != "main" and any(f in CI_CONFIG_PATHS or f.startswith("tools/local-ci/") for f in files):
        parts.append("main's CI steps used, PR edits CI config")
    if kind != "main":
        names = sorted({f.rsplit("/", 1)[-1] if not f.startswith("runner/requirements") else f for f in files
                        if any(fnmatch.fnmatch(f.rsplit("/", 1)[-1], pat) for pat in SENSITIVE_PATTERNS)
                        or fnmatch.fnmatch(f, "runner/requirements*.txt")})
        if names:
            parts.append("PR edits " + ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else ""))
    return "[" + "; ".join(parts) + "] " if parts else ""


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


class State:
    def __init__(self, path: Path):
        self.path = path
        self.data = {"checked": {}, "attempts": {}, "running": {}}
        self.load()

    def load(self):
        try:
            self.data.update(json.loads(self.path.read_text()))
        except (OSError, ValueError):
            pass

    @contextlib.contextmanager
    def txn(self):
        """Exclusive lock around reload, change, save: another process (a manual `check` beside the service)
        cannot have its entries overwritten by a stale copy."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.data = {"checked": {}, "attempts": {}, "running": {}}
            self.load()
            yield self
            self._write()

    def _write(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        os.replace(tmp, self.path)

    def save(self):
        with self.txn_for_write():
            self._write()

    @contextlib.contextmanager
    def txn_for_write(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_suffix(".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            yield

    def done(self, sha): return sha in self.data["checked"]

    def record(self, sha, kind, results):
        with self.txn():
            self.data["checked"][sha] = {"kind": kind, "at": now(), "results": results}
            self.data["attempts"].pop(sha, None)

    def mark_running(self, sha, kind):
        with self.txn():
            self.data.setdefault("running", {})[sha] = {"kind": kind, "pid": os.getpid(), "start": proc_start(os.getpid()), "at": now()}

    def clear_running(self, sha):
        with self.txn():
            self.data.setdefault("running", {}).pop(sha, None)

    def recover(self):
        """Markers left by a bot that died mid-job (its pid is gone, or was recycled by another process) count as
        one failed attempt each, so a job that kills the bot (OOM, crash) cannot cause an endless restart loop.
        Returns [(sha, kind, attempts)]."""
        out = []
        with self.txn():
            for sha, v in list(self.data.setdefault("running", {}).items()):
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


# ------------------------------------------------------------------ GitHub (host side only)

class GitHub:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def api(self, *args, check=True):
        return sh([*self.cfg.gh, "api", *args], env=host_env(self.cfg), timeout=120, check=check).stdout

    def open_prs(self):
        out = self.api(f"repos/{self.cfg.repo}/pulls?state=open&per_page=100", "--paginate",
                       "--jq", '.[] | {number: .number, sha: .head.sha, draft: .draft, repo: .head.repo.full_name, assoc: .author_association, login: .user.login}')
        return [json.loads(l) for l in out.splitlines() if l.strip()]

    def main_head(self):
        return self.api(f"repos/{self.cfg.repo}/branches/main", "--jq", ".commit.sha").strip()

    def pr_head(self, number):
        return self.api(f"repos/{self.cfg.repo}/pulls/{number}", "--jq", ".head.sha").strip()

    def post_status(self, sha, context, state, description):
        self.api("-X", "POST", f"repos/{self.cfg.repo}/statuses/{sha}",
                 "-f", f"state={state}", "-f", f"context={context}", "-f", f"description={trim(description)}")


# ------------------------------------------------------------------ source mirror + worktrees

def git_env(cfg: Config, fetch=False):
    """Environment for every host-side git call: no user or system git config (so no git-lfs filters, no credential
    store, no hooks from there) and nothing that could prompt. Only a fetch gets HOME (for the gh credential helper)."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_LFS_SKIP_SMUDGE": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_ATTR_NOSYSTEM": "1",
           "TMPDIR": cfg.tmpdir, "HOME": os.environ.get("HOME", "/nonexistent") if fetch else "/nonexistent"}
    for k in ("XDG_CONFIG_HOME", "GH_CONFIG_DIR", "GH_HOST") if fetch else ():
        if k in os.environ:
            env[k] = os.environ[k]
    return env


def run_git(cfg: Config, args, *, git_dir=None, fetch=False, check=True, cwd=None, timeout=900):
    """THE way to run git on the host. Fixed -c flags; a fetch is the only call with a credential helper."""
    flags = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
             "-c", f"protocol.file.allow={'always' if cfg.fetch_url else 'never'}",   # a local path only in tests
             "-c", "core.attributesFile=/dev/null", "-c", "credential.helper="]
    if fetch and not cfg.fetch_url:
        flags += ["-c", f"credential.helper={cfg.git_helper}"]
    argv = [cfg.git, *flags, *(["--git-dir", str(git_dir)] if git_dir else []), *args]
    return sh(argv, env=git_env(cfg, fetch), timeout=timeout, check=check, cwd=cwd)


class Source:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def git(self, *args, check=True, cwd=None, fetch=False):
        return run_git(self.cfg, args, git_dir=self.cfg.mirror, fetch=fetch, check=check, cwd=cwd)

    def ensure(self):
        self.cfg.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.work_dir.mkdir(parents=True, exist_ok=True)
        if not (self.cfg.mirror / "HEAD").exists():
            run_git(self.cfg, ["init", "-q", "--bare", str(self.cfg.mirror)])

    def fetch(self, pr_numbers):
        self.ensure()
        url = self.cfg.fetch_url or f"https://github.com/{self.cfg.repo}.git"
        specs = ["+refs/heads/main:refs/ci/main"] + [f"+refs/pull/{n}/head:refs/ci/pr-{n}" for n in pr_numbers]
        # The token stays inside the git/gh processes on the host.
        self.git("fetch", "-q", "--no-tags", url, *specs, fetch=True)

    def has(self, sha):
        return self.git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0

    def has_ref(self, ref):
        return self.git("rev-parse", "-q", "--verify", ref, check=False).returncode == 0

    def changed_files(self, sha, kind):
        """Every path touched; --no-renames so both sides of a rename and every deletion count."""
        if kind.startswith("pr-") and self.has_ref("refs/ci/main"):
            r = self.git("diff", "--no-renames", "--name-only", "-z", f"refs/ci/main...{sha}")
        else:
            r = self.git("diff", "--no-renames", "--name-only", "-z", f"{sha}^", sha, check=False)
            if r.returncode != 0:  # root commit
                r = self.git("ls-tree", "-r", "--name-only", "-z", sha)
        return [f for f in r.stdout.split("\0") if f]

    def blob(self, ref, path):
        """Contents of a regular file read from git objects, never from a checkout (a symlink is refused)."""
        r = self.git("ls-tree", "-z", ref, "--", path, check=False)
        entry = r.stdout.strip("\0")
        if not entry:
            raise FileNotFoundError(f"{path} not in {ref[:12]}")
        meta, _, name = entry.partition("\t")
        mode, typ, oid = meta.split()
        if typ != "blob" or mode not in ("100644", "100755") or name != path:
            raise ValueError(f"{path} in {ref[:12]} is not a regular file (mode {mode})")
        return self.git("cat-file", "blob", oid).stdout

    def exists(self, ref, path):
        return bool(self.git("ls-tree", "-z", ref, "--", path, check=False).stdout.strip("\0"))

    def add_worktree(self, sha):
        p = self.cfg.work_dir / sha
        self.remove_worktree(sha)
        self.git("worktree", "add", "-q", "--detach", str(p), sha)
        return p

    def remove_worktree(self, sha):
        p = self.cfg.work_dir / sha
        make_removable(p)
        self.git("worktree", "remove", "--force", str(p), check=False)
        remove_tree(p)
        self.git("worktree", "prune", check=False)


# ------------------------------------------------------------------ sandbox (Docker)

class InfraError(RuntimeError):
    """The bot or Docker failed; the PR code is not at fault."""


class Deferred(InfraError):
    """Not now (low memory or disk): try again on a later cycle; does not count as a failed attempt."""


class Sandbox:
    def __init__(self, cfg: Config, tag: str, log):
        self.cfg, self.tag, self.log = cfg, tag, log
        self.counter = 0
        self.work = None
        self.peak = 0.0
        self.deadline = None
        self.abort = None

    def docker(self, *args, check=True, timeout=120):
        try:
            return sh([*self.cfg.docker, *args], env=host_env(self.cfg), timeout=timeout, check=check)
        except subprocess.TimeoutExpired:
            if check:
                raise InfraError(f"docker {args[0]} timed out after {timeout}s")
            return subprocess.CompletedProcess(args, 124, "", "timed out")

    def rm(self, *names):
        """docker rm -f with a 30 s limit (a hung daemon must not hang the bot)."""
        return self.docker("rm", "-f", *names, check=False, timeout=30)

    def cleanup_stale(self):
        r = self.docker("ps", "-aq", "--filter", f"label={LABEL}", check=False, timeout=30)
        ids = r.stdout.split()
        if ids:
            self.rm(*ids)

    def registry_addresses(self):
        """Public IPv4 addresses of the registries, resolved here on the host. The job gets no DNS at all."""
        out = {}
        for h in REGISTRY_HOSTS:
            try:
                ips = [ip for ip in self.cfg.resolve(h) if ipaddress.ip_address(ip).is_global][:4]
            except (OSError, ValueError) as e:
                raise InfraError(f"cannot resolve {h}: {e}")
            if not ips:
                raise InfraError(f"no public address for {h}")
            out[h] = ips
        return out

    def start_sidecar(self):
        name = f"ci-egress-{self.tag}"
        self.rm(name)
        addrs = self.registry_addresses()
        hosts = [x for h, ips in addrs.items() for x in ("--add-host", f"{h}:{ips[0]}")]
        allow = ",".join(ip for ips in addrs.values() for ip in ips)
        try:
            self.docker("run", "-d", "--name", name, "--label", LABEL, "--network", "bridge", *hosts, "-e", f"CI_ALLOW_IPS={allow}",
                        "--cap-drop", "ALL", "--cap-add", "NET_ADMIN", "--security-opt", "no-new-privileges",
                        "--read-only", "--tmpfs", "/tmp", "--memory", "64m", "--pids-limit", "64",
                        "--entrypoint", "/bin/sh", "--mount", f"type=bind,src={self.cfg.egress_script},dst=/egress.sh,readonly",
                        self.cfg.egress_image, "/egress.sh")
        except RuntimeError as e:
            raise InfraError(f"cannot start egress sidecar: {e}")
        for _ in range(40):
            if self.docker("exec", name, "test", "-f", "/tmp/egress.ready", check=False).returncode == 0:
                return name
            if self.docker("inspect", "-f", "{{.State.Running}}", name, check=False).stdout.strip() != "true":
                break
            time.sleep(0.5)
        logs = self.docker("logs", name, check=False)
        self.rm(name)
        raise InfraError("egress sidecar did not become ready: " + trim(logs.stdout + logs.stderr, 200))

    def stop_sidecar(self, name):
        self.rm(name)

    def run_args(self, image, workdir, network, name, extra=()):
        return ["run", "--rm", "--name", name, "--label", LABEL, "--network", network,
                "--init", "--user", "1000:1000", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--stop-timeout", "10",
                "--pids-limit", str(self.cfg.pids), "--memory", self.cfg.memory, "--memory-swap", self.cfg.memory,
                "--cpus", self.cfg.cpus, "--read-only", "--tmpfs", "/tmp:size=1g,mode=1777,exec",
                "--mount", f"type=bind,src={self.work},dst=/ci/work", "-w", workdir,
                "-e", "HOME=/tmp", "-e", "CI=true", "-e", "PYTHONDONTWRITEBYTECODE=1",
                *extra, "-e", "NPM_CONFIG_UPDATE_NOTIFIER=false", "-e", "PIP_DISABLE_PIP_VERSION_CHECK=1",
                image]

    def pump(self, stream, buf):
        """Binary reads with a cap per line: one endless line cannot grow the bot's memory."""
        for line in iter_capped_lines(stream.fileno()):
            buf.add(line + "\n"); self.log(line)

    def run_step(self, image, workdir, cmd, network, step_label, extra=()):
        """Run one shell command in a fresh container. Returns (exit code, output tail)."""
        self.counter += 1
        name = f"ci-job-{self.tag}-{self.counter}"
        remaining = (self.deadline - time.time()) if self.deadline else STEP_TIMEOUT
        if remaining <= 0:
            self.log(f"\n=== {step_label}: not started, the whole-job time limit is used up")
            return 124, "job time limit reached\n"
        limit = int(min(STEP_TIMEOUT, remaining))
        # `timeout` inside the container: it cannot outlive its step even if this bot is killed.
        argv = [*self.cfg.docker, *self.run_args(image, workdir, network, name, extra),
                "timeout", "-k", "10", str(limit), "sh", "-c", cmd]
        self.log(f"\n=== {step_label}: {cmd}  [network: {'none' if network == 'none' else 'egress allow-list'}]")
        t0 = time.time()
        buf = TailBuffer()
        self.abort = None
        try:
            p = subprocess.Popen(argv, env=host_env(self.cfg), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        except OSError as e:
            raise InfraError(f"cannot run docker: {e}")
        def pump():
            self.pump(p.stdout, buf)
        th = threading.Thread(target=pump, daemon=True); th.start()
        stop = threading.Event()
        def sample():
            tick = 0
            while not stop.wait(self.cfg.sample_interval):
                tick += 1
                where = self.cfg.stat_path()
                if self.cfg.free_bytes(where) < self.cfg.kill_free_gb * 2**30:
                    self.abort = f"free disk space fell below {self.cfg.kill_free_gb:g} GB"
                elif self.cfg.free_inodes(where) < self.cfg.kill_free_inodes:
                    self.abort = f"free inodes fell below {self.cfg.kill_free_inodes}"
                if self.abort:
                    self.log(f"--- {self.abort}: killing the job container")
                    self.rm(name)
                    return
                if tick % 15 == 0:
                    r = self.docker("stats", "--no-stream", "--format", "{{.MemUsage}}", name, check=False)
                    m = re.match(r"([\d.]+)(\w+)", r.stdout.strip())
                    if m:
                        mb = float(m.group(1)) * {"B": 1/1048576, "KiB": 1/1024, "MiB": 1, "GiB": 1024}.get(m.group(2), 0)
                        self.peak = max(self.peak, mb); self.log(f"[mem] {mb:.0f} MiB (peak {self.peak:.0f})")
        threading.Thread(target=sample, daemon=True).start()
        try:
            p.wait(timeout=limit + 30)
        except subprocess.TimeoutExpired:
            stop.set(); self.rm(name)
            self.log(f"--- timed out after {limit}s")
            p.wait(); th.join(5); p.stdout.close()
            return 124, buf.text()
        th.join(10)
        stop.set()
        p.stdout.close()
        out = buf.text()
        if self.abort:
            raise InfraError(self.abort)
        if p.returncode == 125 and "docker:" in out[:200]:
            raise InfraError("docker could not start the container: " + trim(out, 200))
        self.log(f"--- exit {p.returncode} in {time.time() - t0:.1f}s")
        return p.returncode, out

    def probe_blocked(self, sidecar):
        """The job must not reach the host (docker bridge gateway, e.g. its sshd on port 22): the connection must
        be refused by the sidecar's reject rule (EHOSTUNREACH, 'No route to host'), not merely fail somehow."""
        host, port = self.cfg.bridge_probe.rsplit(":", 1)
        cmd = (f"timeout 5 bash -c 'exec 3<>/dev/tcp/{shlex.quote(host)}/{shlex.quote(port)}' 2>&1 "
               f"&& echo REACHABLE || echo BLOCKED")
        code, out = self.run_step(self.cfg.node_image, "/ci/work", cmd, f"container:{sidecar}", "network self-check")
        if "REACHABLE" in out or "BLOCKED" not in out or "No route to host" not in out:
            raise InfraError(f"sandbox network self-check failed: {self.cfg.bridge_probe} is not refused by the egress rules")


# ------------------------------------------------------------------ jobs

@dataclass
class JobCtx:
    src: object
    sha: str
    workdir: str          # from main's ci.yml
    steps: list           # from main's ci.yml (never from the PR)
    pins_dir: Path | None = None


def run_dash(sb: Sandbox, ctx: JobCtx, log, skip=()):
    steps = ctx.steps
    if not steps:
        return "failure", "cannot read the dash steps from main's ci.yml"
    cwd = f"/ci/work/{ctx.workdir}"
    summary = ""
    side = None
    try:
        for i, cmd in enumerate(steps, 1):
            label = f"dash {i}/{len(steps)}"
            if i in skip:
                log(f"=== {label}: skipped by --skip-dash-steps: {cmd}")
                continue
            if needs_network(cmd):
                side = sb.start_sidecar()
                sb.probe_blocked(side)
                net = f"container:{side}"
            else:
                net = "none"
                if side:
                    sb.stop_sidecar(side); side = None
            run_cmd = re.sub(r"\bnpx vitest run\b", "npx vitest run --maxWorkers=2", cmd)  # deviates from ci.yml: memory
            code, out = sb.run_step(sb.cfg.node_image, cwd, run_cmd, net, label)
            if "vitest" in cmd:
                summary = (summary + "; " if summary else "") + (count_summary(out) or "")
            if code != 0:
                tests = count_summary(out)
                return "failure", f"step {i}/{len(steps)} failed: {cmd} (exit {code}{', ' + tests if tests else ''})"
    finally:
        if side:
            sb.stop_sidecar(side)
    return "success", f"all {len(steps)} steps passed" + (f" ({summary.strip('; ')})" if summary.strip("; ") else "")


def run_runner(sb: Sandbox, ctx: JobCtx, log, skip=()):
    if not ctx.src.exists(ctx.sha, "runner/requirements.txt"):
        return "success", "no runner/ in this commit, skipped"
    try:
        pins = parse_pins(ctx.src.blob(ctx.sha, "backend/requirements-dev.txt"))
    except FileNotFoundError:
        pins = []
    except ValueError as e:
        return "failure", f"refused backend/requirements-dev.txt: {e}"
    # The pins reach the container as a read-only file, never inside a command line.
    (ctx.pins_dir / "pins.txt").write_text("\n".join(pins) + "\n")
    pins_mount = ("--mount", f"type=bind,src={ctx.pins_dir},dst=/ci/pins,readonly")
    install = "pip install --no-cache-dir --target /ci/work/.ci-pydeps -r runner/requirements.txt -r /ci/pins/pins.txt"
    side = sb.start_sidecar()
    try:
        sb.probe_blocked(side)
        code, out = sb.run_step(sb.cfg.python_image, "/ci/work", install, f"container:{side}", "runner 1/2", extra=pins_mount)
    finally:
        sb.stop_sidecar(side)
    if code != 0:
        return "failure", f"step 1/2 failed: pip install (exit {code})"
    code, out = sb.run_step(sb.cfg.python_image, "/ci/work", "PYTHONPATH=/ci/work/.ci-pydeps python -m pytest runner/tests -q -p no:cacheprovider",
                            "none", "runner 2/2",
                            extra=("--mount", f"type=bind,src={HERE / 'python3.sh'},dst=/usr/bin/python3,readonly"))
    tests = count_summary(out)
    if code != 0:
        return "failure", f"step 2/2 failed: pytest runner/tests (exit {code}{', ' + tests if tests else ''})"
    return "success", f"pytest runner/tests passed" + (f" ({tests})" if tests else "")


# ------------------------------------------------------------------ controller

class Bot:
    def __init__(self, cfg: Config, dry_run=False, out=print):
        self.cfg, self.dry, self.out = cfg, dry_run, out
        self.gh = GitHub(cfg)
        self.src = Source(cfg)
        self.state = State(cfg.state_file)
        self.skip_dash = ()
        self.sandbox = None

    # -- statuses
    def status(self, sha, context, state, desc):
        if self.dry:
            self.out(f"  [dry-run] status {sha[:8]} {context} {state}: {trim(desc)}")
        else:
            self.gh.post_status(sha, context, state, desc)

    def status_payload(self, sha, context, state, desc):
        return {"sha": sha, "context": context, "state": state, "description": trim(desc)}

    # -- listing
    def discover(self):
        """Return [(sha, kind)] of unchecked heads: open PRs and main."""
        prs = self.gh.open_prs()
        main = self.gh.main_head()
        found, seen = [], set()
        for pr in prs:
            if not self.trusted(pr):
                self.out(f"  skipping PR #{pr.get('number')}: not from this repo or not from a trusted author")
                continue
            if pr["sha"] not in seen:
                seen.add(pr["sha"]); found.append((pr["sha"], f"pr-{pr['number']}"))
        if main not in seen:
            found.append((main, "main"))
        return [(s, k) for s, k in found if not self.state.done(s)]

    def trusted(self, pr):
        """Only branches of this repository, opened by an owner/member or an allow-listed author (no forks)."""
        if (pr.get("repo") or "").lower() != self.cfg.repo.lower():
            return False
        return pr.get("assoc") in TRUSTED_ASSOCIATIONS or pr.get("login") in self.cfg.allow_authors

    def resolve_target(self, target):
        if target == "main":
            return self.gh.main_head(), "main"
        if re.fullmatch(r"#?\d{1,6}", target):
            n = int(target.lstrip("#"))
            return self.gh.pr_head(n), f"pr-{n}"
        if re.fullmatch(r"[0-9a-f]{7,40}", target):
            for sha, kind in [(p["sha"], f"pr-{p['number']}") for p in self.gh.open_prs()] + [(self.gh.main_head(), "main")]:
                if sha.startswith(target):
                    return sha, kind
            return target, "sha"
        raise SystemExit(f"cannot understand target {target!r}")

    # -- one job under the shared lock
    def acquire_lock(self):
        self.cfg.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.cfg.lock_file, "a")
        deadline = time.time() + self.cfg.lock_wait
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fh
            except OSError:
                if time.time() > deadline:
                    fh.close(); raise InfraError("heavy lock busy for too long")
                time.sleep(0.2)

    def wait_for_memory(self, log):
        """Do not start a heavy job while the laptop is short of RAM (checked every minute, up to 20 min).
        After that the job is deferred to a later cycle; it never runs on a starved machine."""
        waited = 0.0
        while True:
            avail = self.cfg.mem_avail_mb()
            if avail is None or avail >= self.cfg.mem_need_mb:
                log(f"memory available: {avail} MiB (waited {waited:.0f}s)")
                return
            if waited >= self.cfg.mem_wait_max:
                raise Deferred(f"only {avail} MiB of RAM available after {waited:.0f}s; will retry later")
            time.sleep(self.cfg.mem_poll); waited += self.cfg.mem_poll

    def check_disk(self):
        where = self.cfg.stat_path()
        free = self.cfg.free_bytes(where)
        if free < self.cfg.min_free_gb * 2**30:
            raise Deferred(f"only {free / 2**30:.1f} GB of disk free (need {self.cfg.min_free_gb:g}); will retry later")
        inodes = self.cfg.free_inodes(where)
        if inodes < self.cfg.min_free_inodes:
            raise Deferred(f"only {inodes} free inodes (need {self.cfg.min_free_inodes}); will retry later")

    def run_job(self, sha, kind, full=False, only=None):
        cfg = self.cfg
        cfg.log_dir.mkdir(parents=True, exist_ok=True)
        logf = CappedLog(cfg.log_dir / f"{sha}.log")
        log = logf.write
        log(f"##### local-ci {now()} sha={sha} kind={kind} dry_run={self.dry}")
        self.out(f"job {sha[:8]} ({kind}): starting")
        t0 = time.time()
        lock = None
        pins_dir = None
        if not self.dry:
            self.state.mark_running(sha, kind); self.state.save()
        try:
            if not self.src.has(sha) or not self.src.has_ref("refs/ci/main"):
                self.src.fetch([int(kind[3:])] if kind.startswith("pr-") else [])
            if not self.src.has(sha):
                raise InfraError("commit not found in mirror (PR head moved?)")
            files = self.src.changed_files(sha, kind)
            log(f"changed files: {len(files)}")
            if is_docs_only(files) and not full:
                results = {c: ("success", "docs-only change, checks skipped") for c in CONTEXTS}
                for c, (s, d) in results.items():
                    self.status(sha, c, s, d)
                self.finish(sha, kind, results, t0)
                return results
            self.check_disk()
            try:
                workdir, steps = parse_ci_steps(self.src.blob("refs/ci/main", ".github/workflows/ci.yml"))
            except (FileNotFoundError, ValueError) as e:
                raise InfraError(f"cannot read main's ci.yml: {e}")
            note = change_note(files, kind)
            for c in CONTEXTS:
                self.status(sha, c, "pending", note + "running on the local CI bot")
            lock = self.acquire_lock()
            log(f"lock acquired after {time.time() - t0:.0f}s")
            self.wait_for_memory(log)
            self.check_disk()
            wt = self.src.add_worktree(sha)
            pins_dir = Path(tempfile.mkdtemp(prefix="ci-pins-", dir=cfg.tmpdir))
            sb = Sandbox(cfg, sha[:8], log)
            self.sandbox = sb
            sb.work = wt
            sb.deadline = time.time() + cfg.job_timeout
            sb.cleanup_stale()
            ctx = JobCtx(self.src, sha, workdir, steps, pins_dir)
            results = {}
            try:
                for name, fn in (("local-ci/dash", run_dash), ("local-ci/runner", run_runner)):
                    if only and not name.endswith(only):
                        continue
                    t1 = time.time(); sb.peak = 0.0
                    try:
                        state, desc = fn(sb, ctx, log, self.skip_dash if fn is run_dash else ())
                    finally:
                        sb.cleanup_stale()
                    log(f"peak container memory sampled: {sb.peak:.0f} MiB")
                    desc = f"{desc} in {time.time() - t1:.0f}s"
                    if note:
                        desc = f"{trim(desc, 140 - len(note))} {note.strip()}"
                    results[name] = (state, desc)
                    self.status(sha, name, state, desc)
            finally:
                self.src.remove_worktree(sha)
            self.finish(sha, kind, results, t0)
            return results
        except Deferred as e:
            log(f"DEFERRED: {e}")
            self.out(f"job {sha[:8]}: deferred: {e}")
            return None
        except Exception as e:      # InfraError, a git/docker failure, anything else: one failed attempt, never a stuck queue
            log(f"INFRA ERROR: {type(e).__name__}: {e}")
            n = 0 if self.dry else self.state.bump(sha)
            self.out(f"job {sha[:8]}: infrastructure error: {e}")
            if n >= MAX_ATTEMPTS or self.dry:
                for c in CONTEXTS:
                    self.status(sha, c, "error", f"local CI could not run: {e}")
                if not self.dry:
                    self.state.record(sha, kind, {c: ("error", str(e)) for c in CONTEXTS}); self.state.save()
            else:
                self.state.save()
            return None
        finally:
            self.sandbox = None
            if not self.dry:
                self.state.clear_running(sha); self.state.save()
            if pins_dir:
                shutil.rmtree(pins_dir, ignore_errors=True)
            if lock:
                lock.close()
            logf.close()

    def finish(self, sha, kind, results, t0):
        if not self.dry:
            self.state.record(sha, kind, results)
            self.state.save()
        for c, (s, d) in results.items():
            self.out(f"  {c}: {s} - {d}")
        self.out(f"job {sha[:8]}: done in {time.time() - t0:.0f}s")

    # -- commands
    def recover_markers(self):
        if self.dry:
            return
        self.state = State(self.cfg.state_file)
        for sha, kind, n in self.state.recover():
            self.out(f"job {sha[:8]}: a previous bot died during this job; counted as failed attempt {n}")
            if n >= MAX_ATTEMPTS:
                for c in CONTEXTS:
                    self.status(sha, c, "error", "local CI bot died while checking this commit (3 times)")
                self.state.record(sha, kind, {c: ("error", "bot died during the job") for c in CONTEXTS})
        self.state.save()

    def startup_cleanup(self):
        """At service start: remove job containers a killed bot left behind (under the lock, so no live job is hit)."""
        self.recover_markers()
        try:
            lock = self.acquire_lock()
        except InfraError:
            return
        try:
            Sandbox(self.cfg, "startup", lambda s: None).cleanup_stale()
        finally:
            lock.close()

    def run_once(self):
        self.prune_logs()
        todo = self.discover()
        self.out(f"{len(todo)} unchecked head(s)")
        if todo:
            self.src.fetch([int(k[3:]) for _, k in todo if k.startswith("pr-")])
        for sha, kind in todo:
            try:
                self.run_job(sha, kind)
            except Exception as e:      # one bad job never blocks the others
                self.out(f"job {sha[:8]}: unexpected error: {type(e).__name__}: {e}")
        return len(todo)

    def check(self, target, full=False, only=None):
        sha, kind = self.resolve_target(target)
        self.src.fetch([int(kind[3:])] if kind.startswith("pr-") else [])
        return self.run_job(sha, kind, full=full, only=only)

    def prune_logs(self):
        cutoff = time.time() - self.cfg.log_days * 86400
        if self.cfg.log_dir.is_dir():
            for f in self.cfg.log_dir.glob("*.log"):
                if f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)

    def show_status(self):
        c = self.state.data["checked"]
        self.out(f"state file: {self.cfg.state_file}  ({len(c)} checked head(s))")
        for sha, v in sorted(c.items(), key=lambda kv: kv[1]["at"])[-15:]:
            res = "; ".join(f"{k.split('/')[1]}={r[0]}" for k, r in v["results"].items())
            self.out(f"  {v['at']}  {sha[:10]}  {v['kind']:8} {res}")
        if self.state.data["attempts"]:
            self.out(f"retrying after infrastructure errors: {self.state.data['attempts']}")


def selftest_net(cfg: Config):
    """Prove the sandbox network: the host is refused, the registry is reachable, everything else is closed.
    Takes the heavy lock, so its cleanup cannot hit another job's containers."""
    lock = Bot(cfg).acquire_lock()
    sb = Sandbox(cfg, "selftest", lambda s: print(s))
    sb.work = Path(tempfile.mkdtemp(prefix="ci-selftest-", dir=cfg.tmpdir))
    try:
        sb.cleanup_stale()
        side = sb.start_sidecar()
        try:
            try:
                sb.probe_blocked(side); blocked = True
            except InfraError as e:
                print(e); blocked = False
            code, out = sb.run_step(cfg.node_image, "/", "node -e \"fetch('https://registry.npmjs.org/-/ping').then(r=>console.log('registry status',r.status))\"", f"container:{side}", "registry.npmjs.org")
            ok = "registry status 200" in out
            code, out = sb.run_step(cfg.node_image, "/", "node -e \"fetch('https://example.com',{signal:AbortSignal.timeout(5000)}).then(r=>console.log('OPEN',r.status),e=>console.log('closed',e.cause&&e.cause.code))\"", f"container:{side}", "example.com (no DNS, not allowed)")
            other = "closed" in out
        finally:
            sb.stop_sidecar(side)
    finally:
        sb.cleanup_stale()
        shutil.rmtree(sb.work, ignore_errors=True)
        lock.close()
    print(f"host {cfg.bridge_probe} refused (No route to host): {blocked}; registry reachable: {ok}; other names closed: {other}")
    return blocked and ok and other


def main(argv=None):
    ap = argparse.ArgumentParser(prog="local_ci.py", description="Local CI bot for Noosforge-Laboratory/noospire")
    ap.add_argument("--repo", default=Config.repo)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, helptext in (("run-once", "check every unchecked PR head and main, then exit"),
                           ("loop", "run-once every 2 minutes (for the systemd unit)"),
                           ("check", "check one commit (sha, PR number or 'main'), even if already checked"),
                           ("status", "show recorded results"),
                           ("selftest-net", "prove the sandbox network rules")):
        p = sub.add_parser(name, help=helptext)
        if name == "check":
            p.add_argument("target")
            p.add_argument("--skip-dash-steps", default="", help="comma list of dash step numbers to skip (to re-verify a fix; never used by run-once)")
            p.add_argument("--only", choices=["dash", "runner"], help="run just one of the two jobs")
            p.add_argument("--full", action="store_true", help="run the full job even for a docs-only change")
        if name in ("run-once", "loop", "check"):
            p.add_argument("--dry-run", action="store_true", help="do not post statuses or record state")
    a = ap.parse_args(argv)
    cfg = Config(repo=a.repo)
    bot = Bot(cfg, dry_run=getattr(a, "dry_run", False))
    def on_signal(signum, frame):   # containers are removed by the finally blocks while this unwinds
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    bot.skip_dash = tuple(int(x) for x in getattr(a, "skip_dash_steps", "").split(",") if x)
    if a.cmd == "status":
        bot.show_status()
    elif a.cmd == "selftest-net":
        sys.exit(0 if selftest_net(cfg) else 1)
    elif a.cmd == "check":
        res = bot.check(a.target, full=a.full, only=a.only)
        sys.exit(0 if res and all(s == "success" for s, _ in res.values()) else 1)
    elif a.cmd == "run-once":
        bot.startup_cleanup()
        bot.run_once()
    elif a.cmd == "loop":
        bot.startup_cleanup()
        while True:
            try:
                bot.state = State(cfg.state_file)
                bot.run_once()
            except Exception as e:  # keep the service alive; report and retry next cycle
                print(f"cycle failed: {e}", file=sys.stderr, flush=True)
            time.sleep(cfg.interval)


if __name__ == "__main__":
    main()
