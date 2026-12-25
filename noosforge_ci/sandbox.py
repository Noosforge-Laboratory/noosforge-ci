"""Docker sandbox. PR code only ever runs here: throw-away containers, read-only root, no capabilities, only the work
tree mounted, no token, network `none` unless a step asks for the egress allow-list (a sidecar with an nftables
policy: no DNS, TCP 443 only to the public addresses of the allowed hosts, everything private rejected first)."""
from __future__ import annotations

import ipaddress
import re
import shlex
import subprocess
import threading
import time

from .config import Host
from .github import host_env
from .util import sh, trim, iter_capped_lines, TailBuffer

LABEL = "noosforge-ci=1"            # deliberately different from the old bot's label: neither cleans up the other
NAME = "nfci"


class InfraError(RuntimeError):
    """The bot or Docker failed; the PR code is not at fault."""


class Deferred(InfraError):
    """Not now (low memory or disk): try again on a later cycle; does not count as a failed attempt."""


class Sandbox:
    def __init__(self, cfg: Host, tag: str, log):
        self.cfg, self.tag, self.log = cfg, tag, log
        self.counter = 0
        self.work = None
        self.gitdir = None      # the bare mirror behind the worktree: mounted read-only at its own host path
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
        """Public IPv4 addresses of the allowed hosts, resolved here on the host. The job gets no DNS at all."""
        out = {}
        for h in self.cfg.egress_hosts:
            try:
                ips = [ip for ip in self.cfg.resolve(h) if ipaddress.ip_address(ip).is_global][:4]
            except (OSError, ValueError) as e:
                raise InfraError(f"cannot resolve {h}: {e}")
            if not ips:
                raise InfraError(f"no public address for {h}")
            out[h] = ips
        return out

    def start_sidecar(self):
        name = f"{NAME}-egress-{self.tag}"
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

    def git_mount(self):
        """The worktree's `.git` file points at <mirror>/worktrees/<name>: mount the mirror read-only at that same
        absolute path so git works inside the container. It holds only the repository's objects and refs (no
        credentials: the token is used by the host-side fetch only)."""
        if not self.gitdir:
            return []
        return ["--mount", f"type=bind,src={self.gitdir},dst={self.gitdir},readonly"]

    def run_args(self, image, workdir, network, name, extra=(), memory=None, cpus=None):
        memory = memory or self.cfg.memory
        return ["run", "--rm", "--name", name, "--label", LABEL, "--network", network,
                "--init", "--user", "1000:1000", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--stop-timeout", "10",
                "--pids-limit", str(self.cfg.pids), "--memory", memory, "--memory-swap", memory,
                "--cpus", cpus or self.cfg.cpus, "--read-only", "--tmpfs", "/tmp:size=1g,mode=1777,exec",
                "--mount", f"type=bind,src={self.work},dst=/ci/work", *self.git_mount(), "-w", workdir,
                "-e", "HOME=/tmp", "-e", "CI=true", "-e", "PYTHONDONTWRITEBYTECODE=1",
                *extra, "-e", "NPM_CONFIG_UPDATE_NOTIFIER=false", "-e", "PIP_DISABLE_PIP_VERSION_CHECK=1",
                image]

    def pump(self, stream, buf):
        """Binary reads with a cap per line: one endless line cannot grow the bot's memory."""
        for line in iter_capped_lines(stream.fileno()):
            buf.add(line + "\n"); self.log(line)

    def run_step(self, image, workdir, cmd, network, step_label, extra=(), memory=None, cpus=None, timeout=None):
        """Run one shell command in a fresh container. Returns (exit code, output tail)."""
        self.counter += 1
        name = f"{NAME}-job-{self.tag}-{self.counter}"
        cap = timeout or self.cfg.step_timeout
        remaining = (self.deadline - time.time()) if self.deadline else cap
        if remaining <= 0:
            self.log(f"\n=== {step_label}: not started, the whole-job time limit is used up")
            return 124, "job time limit reached\n"
        limit = int(min(cap, remaining))
        # `timeout` inside the container: it cannot outlive its step even if this bot is killed.
        argv = [*self.cfg.docker, *self.run_args(image, workdir, network, name, extra, memory, cpus),
                "timeout", "-k", "10", str(limit), "sh", "-c", cmd]
        self.log(f"\n=== {step_label}: {cmd}  [network: {'none' if network == 'none' else 'egress allow-list'}]")
        t0 = time.time()
        buf = TailBuffer()
        self.abort = None
        try:
            p = subprocess.Popen(argv, env=host_env(self.cfg), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        except OSError as e:
            raise InfraError(f"cannot run docker: {e}")
        th = threading.Thread(target=lambda: self.pump(p.stdout, buf), daemon=True); th.start()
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
        code, out = self.run_step(self.cfg.probe_image, "/ci/work", cmd, f"container:{sidecar}", "network self-check")
        if "REACHABLE" in out or "BLOCKED" not in out or "No route to host" not in out:
            raise InfraError(f"sandbox network self-check failed: {self.cfg.bridge_probe} is not refused by the egress rules")
