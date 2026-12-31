"""Command line: run-once, daemon, serve, status, check, release-check, check-config, selftest-net."""
from __future__ import annotations

import argparse
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path

from . import __version__
from . import guard, notify
from .bot import Bot, Locks
from .config import ConfigError, DEFAULT_CONFIG, Host, load_config
from .jobfile import read_host_jobfile
from .sandbox import InfraError, Sandbox
from .web import serve


def selftest_net(host: Host):
    """Prove the sandbox network: the host is refused, the registry is reachable, everything else is closed.
    Takes the heavy lock, so its cleanup cannot hit another job's containers."""
    lock = Locks(host).acquire()
    sb = Sandbox(host, "selftest", print)
    sb.work = Path(tempfile.mkdtemp(prefix="nfci-selftest-", dir=host.tmpdir))
    try:
        sb.cleanup_stale()
        side = sb.start_sidecar()
        try:
            try:
                sb.probe_blocked(side); blocked = True
            except InfraError as e:
                print(e); blocked = False
            code, out = sb.run_step(host.probe_image, "/", "node -e \"fetch('https://registry.npmjs.org/-/ping').then(r=>console.log('registry status',r.status))\"", f"container:{side}", "registry.npmjs.org")
            ok = "registry status 200" in out
            code, out = sb.run_step(host.probe_image, "/", "node -e \"fetch('https://example.com',{signal:AbortSignal.timeout(5000)}).then(r=>console.log('OPEN',r.status),e=>console.log('closed',e.cause&&e.cause.code))\"", f"container:{side}", "example.com (no DNS, not allowed)")
            other = "closed" in out
        finally:
            sb.stop_sidecar(side)
    finally:
        sb.cleanup_stale()
        shutil.rmtree(sb.work, ignore_errors=True)
        lock.close()
    print(f"host {host.bridge_probe} refused (No route to host): {blocked}; registry reachable: {ok}; other names closed: {other}")
    return blocked and ok and other


def check_config(host: Host, path):
    print(f"config OK: {path}")
    print(f"  data dir: {host.data_dir}   lock: {host.lock_file}   interval: {host.interval}s")
    print(f"  limits: {host.memory}, {host.cpus} cpus, {host.pids} pids, step {host.step_timeout}s, job {host.job_timeout}s")
    for r in host.repos:
        print(f"  repo {r.name}: prefix {r.context_prefix}, profile {r.profile}, comment {'ON' if r.comment else 'off'}, "
              f"{'enabled' if r.enabled else 'DISABLED'}")
    old = guard.old_bot_running()
    problems = 0
    for r in host.repos:
        if r.job_file:
            try:
                names = ", ".join(j.name for j in read_host_jobfile(r.job_file, host).jobs)
                print(f"  job file for {r.name}: {names or 'release only'}")
            except ConfigError as e:
                print(f"  ERROR: {r.name}: {e}")
                problems = 1
    if old:
        print(f"  ERROR: the old noospire bot is running ({old}). This bot refuses to run beside it; see {guard.CUTOVER}.")
        problems = 1
    if host.notify:
        print(f"  messages: {', '.join(n for n, _ in notify.channels(host.notify))}{' (PRs too)' if host.notify.pull_requests else ''}")
        for f in (host.notify.telegram_token_file, host.notify.webhook_url_file):
            try:
                if f:
                    notify.read_secret(f)
            except notify.NotifyError as e:
                print(f"  ERROR: {e}")
                problems = 1
    if host.app:
        present = host.app.private_key_file.is_file()
        print(f"  GitHub App mode: ON (app id {host.app.app_id}); key file {'found' if present else 'NOT FOUND'} (never read by this check)")
        return 1 if (problems or not present) else 0
    print("  GitHub App mode: off (commit statuses through gh)")
    return problems


def build_parser():
    ap = argparse.ArgumentParser(prog="noosforge-ci", description="Self-hosted CI check bot")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help="host config (default %(default)s)")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, help_, dry=False, repo=False):
        p = sub.add_parser(name, help=help_)
        if dry:
            p.add_argument("--dry-run", action="store_true", help="post nothing and record no state (logs are still written)")
        if repo:
            p.add_argument("--repo", action="append", help="limit to this owner/repo (repeatable)")
        return p
    add("run-once", "check every unchecked PR head and default branch of every repo, then exit", dry=True, repo=True)
    add("daemon", "run-once every interval (what the systemd user unit runs)", dry=True, repo=True)
    p = add("serve", "read-only status page on 127.0.0.1")
    p.add_argument("--port", type=int)
    add("status", "show recorded results", repo=True)
    p = add("check", "check one commit (sha, PR number or 'main') of a repo, even if already checked", dry=True)
    p.add_argument("repo"); p.add_argument("target")
    p.add_argument("--full", action="store_true", help="run even when only ignored paths changed")
    p.add_argument("--only", help="run just one job (its name, all variants of a matrix by the job's name, or 'release')")
    p = add("release-check", "build the default branch and write a deploy PLAN (never deploys)", dry=True)
    p.add_argument("repo"); p.add_argument("--base", help="commit the plan is relative to (default: the last release-checked one)")
    add("check-config", "validate the host config and exit")
    add("notify-test", "send one test message to every configured channel")
    add("selftest-net", "prove the sandbox network rules (takes the heavy lock)")
    return ap


def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        host = load_config(Path(a.config))
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        sys.exit(2)
    if a.cmd == "check-config":
        sys.exit(check_config(host, a.config))
    if a.cmd == "notify-test":
        sys.exit(0 if notify.send_test(host, print) else 1)
    def on_signal(signum, frame):       # containers are removed by the finally blocks while this unwinds
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    dry = getattr(a, "dry_run", False)
    if a.cmd == "serve":
        serve(host, a.port)
        return
    if a.cmd == "selftest-net":
        sys.exit(0 if selftest_net(host) else 1)
    instance = None
    if a.cmd in ("run-once", "daemon", "check", "release-check"):
        try:
            instance = guard.acquire_instance(host.data_dir)       # held until the process exits
            if not dry:
                guard.require_old_bot_stopped()
        except guard.Refused as e:
            print(str(e), file=sys.stderr)
            sys.exit(3)
    bot = Bot(host, dry_run=dry, only_repos=getattr(a, "repo", None) if isinstance(getattr(a, "repo", None), list) else None)
    if a.cmd == "status":
        bot.status()
    elif a.cmd in ("check", "release-check"):
        rb = bot.repo_bot(a.repo)
        res = rb.check("main", full=True, only="release", base=a.base) if a.cmd == "release-check" else \
            rb.check(a.target, full=a.full, only=a.only)
        sys.exit(0 if res and all(s == "success" for s, _ in res.values()) else 1)
    elif a.cmd == "run-once":
        bot.startup_cleanup()
        bot.run_once()
    elif a.cmd == "daemon":
        bot.startup_cleanup()
        while True:
            if not dry:
                try:
                    guard.require_old_bot_stopped()
                except guard.Refused as e:
                    print(str(e), file=sys.stderr, flush=True)
                    sys.exit(3)
            try:
                bot.run_once()
            except Exception as e:      # keep the service alive; report and retry next cycle
                print(f"cycle failed: {e}", file=sys.stderr, flush=True)
            time.sleep(host.interval)


if __name__ == "__main__":
    main()
