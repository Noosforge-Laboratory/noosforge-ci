"""The controller: discover unchecked heads for every configured repo, run their jobs one at a time under the shared
heavy lock, and report. It never comments, pushes, merges or deploys; the only GitHub writes are commit statuses
(or check runs in App mode) and, if a repo turns it on, one edited-in-place PR summary comment."""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import functools
import hashlib
import json
import re
import shutil
import signal
import tempfile
import threading
import time
from dataclasses import asdict
from pathlib import Path

from .config import ConfigError, Host, RepoCfg
from .github import GitHub, StatusReporter, AppReporter, AppAuth, Unknown, trusted, summary_body
from . import notify
from .jobfile import JOBFILE, JobSet, parse_jobfile, read_host_jobfile, skip_by_paths, job_selected, change_note, last_slot
from .profiles import profile as builtin_profile
from .release import build_plan, list_artifacts, plan_status, write_plan
from .runner import JobCtx, run_job, spec_of_release
from .sandbox import Deferred, InfraError, Sandbox
from .source import Source, BASE_REF
from .state import State
from .redact import redact
from .util import CappedLog, ago, code_id, now, remove_tree, trim

MAX_ATTEMPTS = 3
out_line = functools.partial(print, flush=True)     # stdout is a pipe under systemd: without flush the journal stays empty
DOCS_TEXT = "docs-only change, checks skipped"


class Dropped(Exception):
    """The PR changed between queueing and running (closed, moved, renamed, author downgraded): run nothing, post nothing."""


class _LockTimeout(BaseException):
    """Raised by the SIGALRM handler to break out of a blocking flock (PEP 475 would retry a plain return)."""


class Locks:
    """The shared heavy lock (also used by deploys and other agents on this laptop)."""
    def __init__(self, host: Host):
        self.host = host

    def _open(self):
        self.host.lock_file.parent.mkdir(parents=True, exist_ok=True)
        return open(self.host.lock_file, "a")

    def try_acquire(self):
        """One non-blocking attempt: the held lock handle, or None when somebody else has it."""
        fh = self._open()
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError:
            fh.close()
            return None

    def acquire(self):
        """Wait for the lock in line (a blocking flock, so the kernel hands it over fairly, like `flock -w` waiters),
        for at most host.lock_wait seconds. The handle is held until close()."""
        fh = self._open()
        deadline = time.time() + self.host.lock_wait
        try:
            if threading.current_thread() is threading.main_thread():
                self._wait_blocking(fh, deadline)
            else:
                self._wait_polling(fh, deadline)     # signals only work in the main thread
            return fh
        except BaseException:
            fh.close()
            raise

    @staticmethod
    def _wait_blocking(fh, deadline):
        waiting = [True]
        def on_alarm(signum, frame):
            # Only while still inside flock: an alarm that lands after the lock is taken (or while the finally below runs) is
            # ignored, so a BaseException can never escape from the cleanup and skip restoring the old handler and timer.
            if waiting[0]:
                raise _LockTimeout()
        old_handler = signal.signal(signal.SIGALRM, on_alarm)
        old_timer = signal.getitimer(signal.ITIMER_REAL)
        try:
            signal.setitimer(signal.ITIMER_REAL, max(deadline - time.time(), 0.001))
            try:
                fcntl.flock(fh, fcntl.LOCK_EX)
                waiting[0] = False
            except _LockTimeout:
                waiting[0] = False
                raise InfraError("heavy lock busy for too long") from None
        finally:
            waiting[0] = False
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old_handler)
            if old_timer[0] > 0:
                signal.setitimer(signal.ITIMER_REAL, old_timer[0], old_timer[1])

    @staticmethod
    def _wait_polling(fh, deadline):
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError:
                if time.time() > deadline:
                    raise InfraError("heavy lock busy for too long")
                time.sleep(0.2)


class RepoBot:
    def __init__(self, host: Host, repo: RepoCfg, dry=False, out=out_line, auth=None):
        self.host, self.repo, self.dry, self.out = host, repo, dry, out
        self.paths = host.paths(repo)
        self.gh = GitHub(host, repo)
        self.src = Source(host, repo, self.paths)
        self.state = State(self.paths.state_file)
        self.locks = Locks(host)
        self.sandbox = None
        self.perm_cache: dict = {}
        self.clock = time.monotonic          # tests inject a fake clock for the permission-cache TTL
        if host.app:
            self.reporter = AppReporter(auth or AppAuth(host.app), self.gh, repo, self.state)
        else:
            self.reporter = StatusReporter(self.gh)

    # ---------------------------------------------------------------- reporting
    def ctx(self, name):
        return f"{self.repo.context_prefix}/{name}"

    def report(self, sha, context, state, desc, *, job=None, seconds=None):
        if self.dry:
            self.out(f"  [dry-run] status {sha[:8]} {context} {state}: {trim(desc)}")
        else:
            self.reporter.status(sha, context, state, desc, job=job, seconds=seconds, log_id=sha[:12])

    def verdict(self, sha, kind, results, only=None):
        """Remember red or green for this branch or PR and tell the channels. A run of one job says nothing about the rest."""
        cfg = self.host.notify
        if kind == "schedule" and cfg and not self.dry:         # each scheduled job is told on its own
            for name in only or ():
                c = self.ctx(name)
                if c in results:
                    self.state.set_map("verdicts", f"schedule:{name}", notify.verdict_of(sha, {c: results[c]}))
            return self.tell()
        if self.dry or not cfg or only or not results or not (kind == "main" or (kind.startswith("pr-") and cfg.pull_requests)):
            return
        target = self.repo.default_branch if kind == "main" else kind
        self.state.set_map("verdicts", target, notify.verdict_of(sha, results))
        self.tell()

    def tell(self):
        try:
            if not self.dry:
                notify.deliver(self.host, self.repo.name, self.state, self.out)
        except Exception as e:           # a message problem never changes a check result
            self.out(f"  message failed: {type(e).__name__}")

    def update_comment(self, number, sha, rows):
        """Optional single PR summary comment (OFF by default). Created once, then edited in place."""
        if self.dry or not self.repo.comment:
            return
        ops = self.reporter.comment_ops()
        body = summary_body(sha, rows)
        cid = self.state.data["comments"].get(str(number))
        try:
            if not cid:
                if isinstance(self.reporter, StatusReporter):
                    cid = ops.find_summary_comment(number, self.reporter.whoami())
                if cid:
                    ops.update_comment(cid, body)
                else:
                    cid = ops.create_comment(number, body)
                self.state.set_map("comments", str(number), cid)
            else:
                ops.update_comment(cid, body)
        except Exception as e:           # a comment problem never changes a check result
            self.out(f"  summary comment failed: {trim(str(e), 120)}")

    # ---------------------------------------------------------------- discovery
    def trusted(self, pr):
        ok, why = trusted(self.gh, self.repo, pr, self.perm_cache, self.clock)
        if ok is None:       # unknown (API error): skip this cycle, post nothing, retry on the next poll
            self.out(f"  PR #{pr.get('number')}: trust unknown, will retry next poll: {redact(why)}")
        elif not ok:
            self.out(f"  skipping PR #{pr.get('number')}: {why}")
        return ok

    def recheck(self, sha, kind, log):
        """Right before a job's code is checked out (after any lock or memory wait): look again, with no cache.
        A PR must still be open, at the same head, from the same repository, by an author still trusted. The default branch must
        still point at the same commit: when it moved (a merge during the wait) the newer head is queued by the next poll, so an
        outdated default-branch job never holds the heavy lock. An unknown answer defers the job; nothing is posted either way."""
        if kind in ("main", "schedule"):
            try:
                head = (self.gh.branch_head() or "").strip()
            except Exception as e:      # any failed lookup is "unknown", never a reason to run
                raise Deferred(f"cannot re-check {self.repo.default_branch}: {redact(str(e))}")
            if not head:
                raise Deferred(f"cannot re-check {self.repo.default_branch}: empty answer")
            if head != sha:
                raise Dropped(f"{self.repo.default_branch} moved ({head[:8]}); the next poll queues it")
            log(f"re-checked {self.repo.default_branch}: same head")
            return
        if not kind.startswith("pr-"):
            return
        n = int(kind[3:])
        try:
            info = self.gh.pr_info(n)
        except Unknown as e:
            raise Deferred(f"cannot re-check PR #{n}: {redact(str(e))}")
        if info.get("state") != "open":
            raise Dropped(f"PR #{n} is no longer open")
        if info.get("sha") != sha:
            raise Dropped(f"PR #{n} head moved ({str(info.get('sha'))[:8]}); the next poll queues it")
        want = self.repo.name.lower()
        if (info.get("repo") or "").lower() != want or (info.get("base") or "").lower() != want:
            raise Dropped(f"PR #{n} head repository is no longer {self.repo.name}")
        ok, why = trusted(self.gh, self.repo, {"repo": info.get("repo"), "assoc": info.get("assoc"), "login": info.get("login")},
                          self.perm_cache, self.clock, fresh=True)
        if ok is None:
            raise Deferred(f"cannot re-check PR #{n}: {redact(why)}")
        if not ok:
            raise Dropped(f"PR #{n} is no longer trusted: {why}")
        log(f"re-checked PR #{n}: still open, same head, same repository, author still trusted")

    def discover(self):
        """[(sha, kind)] of unchecked heads: open PRs of this repo by trusted authors, and the default branch."""
        prs = self.gh.open_prs()
        main = self.main_head = self.gh.branch_head()
        if not self.dry:
            self.state.drop_closed({f"pr-{pr['number']}" for pr in prs})
        found, seen = [], set()
        for pr in prs:
            if not self.trusted(pr):
                continue
            if pr["sha"] not in seen:
                seen.add(pr["sha"]); found.append((pr["sha"], f"pr-{pr['number']}"))
        if main not in seen:
            found.append((main, "main"))
        return [(s, k) for s, k in found if not self.state.done(s)]

    def resolve_target(self, target):
        if target == "main":
            return self.gh.branch_head(), "main"
        if re.fullmatch(r"#?\d{1,6}", target):
            n = int(target.lstrip("#"))
            return self.gh.pr_head(n), f"pr-{n}"
        if re.fullmatch(r"[0-9a-f]{7,40}", target):
            for sha, kind in [(p["sha"], f"pr-{p['number']}") for p in self.gh.open_prs()] + [(self.gh.branch_head(), "main")]:
                if sha.startswith(target):
                    return sha, kind
            return target, "sha"
        raise SystemExit(f"cannot understand target {target!r}")

    # ---------------------------------------------------------------- gates
    def wait_for_memory(self, log):
        """Do not start a heavy job while the laptop is short of RAM (checked every minute, up to 20 min)."""
        waited = 0.0
        while True:
            avail = self.host.mem_avail_mb()
            if avail is None or avail >= self.host.mem_need_mb:
                log(f"memory available: {avail} MiB (waited {waited:.0f}s)")
                return
            if waited >= self.host.mem_wait_max:
                raise Deferred(f"only {avail} MiB of RAM available after {waited:.0f}s; will retry later")
            time.sleep(self.host.mem_poll); waited += self.host.mem_poll

    def check_disk(self):
        where = self.host.stat_path()
        free = self.host.free_bytes(where)
        if free < self.host.min_free_gb * 2**30:
            raise Deferred(f"only {free / 2**30:.1f} GB of disk free (need {self.host.min_free_gb:g}); will retry later")
        inodes = self.host.free_inodes(where)
        if inodes < self.host.min_free_inodes:
            raise Deferred(f"only {inodes} free inodes (need {self.host.min_free_inodes}); will retry later")

    # ---------------------------------------------------------------- jobs
    def jobset(self):
        """Jobs come from the default branch's .noosforge-ci.toml (never the PR's), else the host's job_file, else the built-in
        profile."""
        try:
            text = self.src.blob(BASE_REF, JOBFILE)
        except FileNotFoundError:
            if self.repo.job_file:
                return read_host_jobfile(self.repo.job_file, self.host)
            return builtin_profile(self.repo.profile)
        except ValueError as e:
            raise ConfigError(f"{JOBFILE} on {self.repo.default_branch} is not a regular file: {e}")
        return parse_jobfile(text, self.host)

    def pass_key(self, sha, job):
        """The id of everything that the bot knows to decide a result: the files, the job, its limits and the bot's own code.
        None: the result also depends on something else, so it is never used again."""
        if job.if_exists and not self.src.exists(sha, job.if_exists):
            return None                 # looks at the default branch too, and takes no time anyway
        h = self.host
        parts = [self.src.tree(sha), asdict(job), h.memory, h.cpus, h.pids, h.step_timeout, h.job_timeout, h.egress_hosts,
                 h.egress_image, code_id()]
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    def earlier_pass(self, sha, job):
        """After a merge the default branch often has exactly the files that the PR was checked with. Only a pass counts, and only
        for reuse_hours: a job may install packages or look at the clock."""
        key = self.pass_key(sha, job) if self.repo.reuse_hours else None
        old = self.state.data["passed"].get(key) if key else None
        age = time.time() - old["t"] if old else -1
        if not 0 <= age <= self.repo.reuse_hours * 3600:
            return None
        return f"same files as {old['sha'][:8]}, checked {ago(age)} ago: {old['desc']}"

    def run_job(self, sha, kind, full=False, only=None, base=None, again=False):
        host, repo = self.host, self.repo
        host.paths(repo).log_dir.mkdir(parents=True, exist_ok=True)
        logf = CappedLog(self.paths.log_dir / f"{sha}.log")
        log = logf.write
        log(f"##### noosforge-ci {now()} repo={repo.name} sha={sha} kind={kind} dry_run={self.dry}")
        self.out(f"job {repo.name} {sha[:8]} ({kind}): starting")
        t0 = time.time()
        lock = pins_dir = None
        contexts: list = []
        if not self.dry:
            self.state.mark_running(sha, kind)
        try:
            if not self.src.has(sha) or not self.src.has_ref(BASE_REF):
                self.src.fetch([int(kind[3:])] if kind.startswith("pr-") else [])
            if not self.src.has(sha):
                raise InfraError("commit not found in mirror (PR head moved?)")
            try:
                js = self.jobset()
            except ConfigError as e:
                msg = f"invalid job file: {e}" if repo.job_file else f"invalid job file on {repo.default_branch}: {e}"
                log(msg)
                results = {self.ctx("config"): ("error", msg)}
                self.report(sha, self.ctx("config"), "error", msg, job="config")
                self.finish(sha, kind, results, t0)
                self.verdict(sha, kind, results)
                return results
            if js is None or (not js.jobs and not js.release):
                log("no jobs defined (no .noosforge-ci.toml on the default branch and no profile)")
                self.finish(sha, kind, {}, t0)
                return {}
            files = self.src.changed_files(sha, kind, last_main=self.state.data.get("last_main") or None)
            log(f"changed files: {len(files)}")
            do_release = bool(js.release) and kind == "main"
            # `only` is one name (check --only; a matrix job's name means all its variants) or the names that are due (a scheduled run)
            chosen = [j for j in js.jobs if ({j.name, j.group} & set((only,) if isinstance(only, str) else only) if only else not j.only_scheduled)]
            contexts = [self.ctx(j.name) for j in chosen] + ([self.ctx("release")] if do_release else [])
            # static skips (no container needed)
            results, todo = {}, []
            note = change_note(files, "main" if kind == "schedule" else kind, js.notes)
            noted = lambda d: f"{trim(d, 140 - len(note))} {note.strip()}" if note else d
            docs_only = skip_by_paths(files, js.paths_ignore) and not full
            for j in chosen:
                c = self.ctx(j.name)
                if docs_only:
                    results[c] = ("success", DOCS_TEXT)
                elif not full and not job_selected(files, j):
                    results[c] = ("success", "no matching changes, checks skipped")
                elif not full and skip_by_paths(files, j.paths_ignore):
                    results[c] = ("success", "only ignored paths changed, checks skipped")
                elif not (full or again) and (old := self.earlier_pass(sha, j)):
                    log(f"{j.name}: not run, {old}")
                    results[c] = ("success", noted(old))
                else:
                    todo.append(j)
            rel_todo = False
            if do_release and (not only or only == "release"):
                c = self.ctx("release")
                if docs_only or (not full and skip_by_paths(files, js.release.paths_ignore)):
                    results[c] = ("success", "docs-only change, no release plan")
                else:
                    rel_todo = True
            for c, (s, d) in list(results.items()):
                self.report(sha, c, s, d, job=c.split("/", 1)[1], seconds=0)
            if not todo and not rel_todo:
                self.finish(sha, kind, results, t0)
                self.verdict(sha, kind, results, only)
                self.after_results(kind, sha, results)
                return results
            self.check_disk()
            lock = self.locks.acquire()
            log(f"lock acquired after {time.time() - t0:.0f}s")
            # Under the lock no other job of this bot is alive, so anything labelled noosforge-ci=1 is a leftover of a killed bot.
            Sandbox(host, sha[:8], log).cleanup_stale()
            self.wait_for_memory(log)
            self.check_disk()
            self.recheck(sha, kind, log)          # fresh look at the PR or the default branch, immediately before the checkout
            for j in todo:
                self.report(sha, self.ctx(j.name), "pending", note + "running on the local CI bot", job=j.name)
            if rel_todo:
                self.report(sha, self.ctx("release"), "pending", note + "building the release plan", job="release")
            wt = self.src.add_worktree(sha)
            Path(host.tmpdir).mkdir(parents=True, exist_ok=True)
            pins_dir = Path(tempfile.mkdtemp(prefix="nfci-pins-", dir=host.tmpdir))
            sb = Sandbox(host, sha[:8], log)
            self.sandbox = sb
            sb.work = wt
            sb.gitdir = self.src.paths.mirror
            sb.deadline = time.time() + host.job_timeout
            jctx = JobCtx(self.src, sha, pins_dir, BASE_REF)
            try:
                for j in todo:
                    t1 = time.time(); sb.peak = 0.0
                    try:
                        state, desc = run_job(sb, j, jctx, log)
                    finally:
                        sb.cleanup_stale()
                    log(f"peak container memory sampled: {sb.peak:.0f} MiB")
                    secs = time.time() - t1
                    desc = f"{desc} in {secs:.0f}s"
                    if state == "success" and not self.dry and self.repo.reuse_hours and (key := self.pass_key(sha, j)):
                        self.state.remember_pass(key, sha, desc, self.repo.reuse_hours * 3600)
                    desc = noted(desc)
                    c = self.ctx(j.name)
                    results[c] = (state, desc)
                    self.report(sha, c, state, desc, job=j.name, seconds=secs)
                if rel_todo:
                    self.run_release(sb, js, jctx, sha, files, wt, base, results, log, note)
            finally:
                self.src.remove_worktree(sha)
            self.finish(sha, kind, results, t0)
            self.verdict(sha, kind, results, only)
            self.after_results(kind, sha, results)
            return results
        except Dropped as e:
            msg = redact(str(e))
            log(f"DROPPED: {msg}")
            self.out(f"job {sha[:8]}: dropped: {msg}")
            return None
        except Deferred as e:
            msg = redact(str(e))
            log(f"DEFERRED: {msg}")
            self.out(f"job {sha[:8]}: deferred: {msg}")
            return None
        except Exception as e:      # InfraError, a git/docker failure, anything else: one failed attempt, never a stuck queue
            msg = redact(str(e))
            log(f"INFRA ERROR: {type(e).__name__}: {msg}")
            n = 0 if self.dry else self.state.bump(sha)
            self.out(f"job {sha[:8]}: infrastructure error: {msg}")
            if n >= MAX_ATTEMPTS or self.dry:
                for c in contexts or [self.ctx("ci")]:
                    self.report(sha, c, "error", f"local CI could not run: {msg}", job=c.split("/", 1)[1])
                if not self.dry:
                    results = {c: ("error", msg) for c in contexts or [self.ctx("ci")]}
                    self.state.record(sha, kind, results)
                    self.verdict(sha, kind, results, only if kind == "schedule" else None)
                    return results
            return None
        finally:
            self.sandbox = None
            if not self.dry:
                self.state.clear_running(sha)
            if pins_dir:
                shutil.rmtree(pins_dir, ignore_errors=True)
            if lock:
                lock.close()
            logf.close()

    def run_release(self, sb, js: JobSet, jctx, sha, files, wt, base, results, log, note):
        spec = js.release
        c = self.ctx("release")
        t1 = time.time(); sb.peak = 0.0
        try:
            state, desc = run_job(sb, spec_of_release(spec), jctx, log)
        finally:
            sb.cleanup_stale()
        base = self.release_base(base)
        changed = self.src.changed_files(sha, "main", base=base) if base else self.src.changed_files(sha, "main")
        artifacts, art_err = list_artifacts(wt, spec.workdir, spec.artifacts) if state == "success" else ([], None)
        plan = build_plan(repo=self.repo.name, sha=sha, base=base, spec=spec, changed=changed, tree=self.src.list_files(sha),
                          build_state=state, build_desc=desc, artifacts=artifacts, artifacts_error=art_err)
        pstate, pdesc = plan_status(plan)
        secs = time.time() - t1
        pdesc = f"{pdesc}"
        if note:
            pdesc = f"{trim(pdesc, 140 - len(note))} {note.strip()}"
        if not self.dry:
            write_plan(self.paths.plan_dir, plan)
            self.state.set_map("last_release", self.repo.default_branch, sha)
        else:
            self.out(f"  [dry-run] release plan not written: {plan['changed_parts']} migrations={plan['migrations']['new']}")
        results[c] = (pstate, pdesc)
        self.report(sha, c, pstate, pdesc, job="release", seconds=secs)

    def release_base(self, base):
        cands = [base] if base else []
        cands.append(self.state.data["last_release"].get(self.repo.default_branch))
        for b in cands:
            if b and re.fullmatch(r"[0-9a-fA-F]{7,40}", b) and self.src.has(b):
                return b
        return None

    def after_results(self, kind, sha, results):
        if kind.startswith("pr-") and results:
            rows = [(c.split("/", 1)[1], s, None, sha[:12]) for c, (s, d) in results.items()]
            self.update_comment(int(kind[3:]), sha, rows)

    def finish(self, sha, kind, results, t0):
        if not self.dry:
            self.state.record(sha, kind, results)
        for c, (s, d) in results.items():
            self.out(f"  {c}: {s} - {d}")
        self.out(f"job {sha[:8]}: done in {time.time() - t0:.0f}s")

    # ---------------------------------------------------------------- commands
    def recover_markers(self):
        if self.dry:
            return
        self.state = State(self.paths.state_file)
        for sha, kind, n in self.state.recover():
            self.out(f"job {sha[:8]}: a previous bot died during this job; counted as failed attempt {n}")
            if n >= MAX_ATTEMPTS:
                c = self.ctx("ci")
                self.report(sha, c, "error", "local CI bot died while checking this commit (3 times)", job="ci")
                results = {c: ("error", "bot died during the job")}
                self.state.record(sha, kind, results)
                self.verdict(sha, kind, results)
                if kind == "schedule":           # which jobs were due is not known any more: none of them runs again before its next time
                    self.state.set_map("scheduled", "*", time.time())

    def run_once(self):
        self.prune_logs()
        self.tell()                              # messages that could not be sent before
        todo = self.discover()
        if not self.dry:
            self.state.set_queue(todo)
        self.out(f"{self.repo.name}: {len(todo)} unchecked head(s)")
        if todo:
            self.src.fetch([int(k[3:]) for _, k in todo if k.startswith("pr-")])
        for sha, kind in todo:
            try:
                self.run_job(sha, kind)
            except Exception as e:      # one bad job never blocks the others
                self.out(f"job {sha[:8]}: unexpected error: {type(e).__name__}: {e}")
        if not self.dry:
            self.state.set_queue([])
            self.run_scheduled()
        return len(todo)

    def run_scheduled(self):
        """Run the jobs whose time has come on the default branch, even though that commit was checked before. A time that
        passed while the machine was off is made up for once. A job seen for the first time waits for its next time."""
        sha = self.main_head
        if not self.state.done(sha) or not self.src.has_ref(BASE_REF):
            return                               # the commit's own check comes first
        try:
            js = self.jobset()
        except ConfigError:
            return                               # already reported on the default branch
        jobs = {j.name: j for j in js.jobs if j.schedule} if js else {}
        last = self.state.data["scheduled"]
        for name in [n for n in last if n != "*" and n not in jobs]:
            self.state.set_map("scheduled", name, None)
        for name in [n for n in jobs if n not in last]:
            self.state.set_map("scheduled", name, time.time())
        last = self.state.data["scheduled"]
        due = tuple(n for n, j in jobs.items() if last_slot(j.schedule, datetime.datetime.now()) > max(last[n], last.get("*", 0)))
        if not due:
            return
        started = time.time()
        self.out(f"{self.repo.name}: scheduled: {', '.join(due)}")
        if self.run_job(sha, "schedule", full=True, only=due) is not None:      # None: deferred or to be retried
            for name in due:
                self.state.set_map("scheduled", name, started)

    def check(self, target, full=False, only=None, base=None):
        sha, kind = self.resolve_target(target)
        self.src.fetch([int(kind[3:])] if kind.startswith("pr-") else [])
        return self.run_job(sha, kind, full=full, only=only, base=base, again=True)     # asked for by hand: always runs

    def prune_logs(self):
        cutoff = time.time() - self.host.log_days * 86400
        for d, pat in ((self.paths.log_dir, "*.log"), (self.paths.plan_dir, "*.json")):
            if d.is_dir():
                for f in d.glob(pat):
                    if f.stat().st_mtime < cutoff:
                        f.unlink(missing_ok=True)

    def show_status(self):
        self.state = State(self.paths.state_file)
        c = self.state.data["checked"]
        self.out(f"{self.repo.name}: state {self.paths.state_file}  ({len(c)} checked head(s))")
        for sha, v in sorted(c.items(), key=lambda kv: kv[1]["at"])[-15:]:
            res = "; ".join(f"{k.split('/', 1)[-1]}={r[0]}" for k, r in v["results"].items())
            self.out(f"  {v['at']}  {sha[:10]}  {v['kind']:8} {res}")
        if self.state.data["queued"]:
            self.out(f"  queued: {[q['sha'][:8] for q in self.state.data['queued']]}")
        if self.state.data["running"]:
            self.out(f"  running: {[s[:8] for s in self.state.data['running']]}")
        if self.state.data["attempts"]:
            self.out(f"  retrying after infrastructure errors: {self.state.data['attempts']}")


class Bot:
    """All configured repos, one job at a time (the heavy lock is global to the machine)."""
    def __init__(self, host: Host, dry_run=False, out=out_line, only_repos=None, auth=None):
        self.host, self.dry, self.out = host, dry_run, out
        auth = auth or (AppAuth(host.app) if host.app else None)
        self.repos = [RepoBot(host, r, dry_run, out, auth) for r in host.repos
                      if r.enabled and (not only_repos or r.name.lower() in {x.lower() for x in only_repos})]

    def repo_bot(self, name):
        for r in self.repos:
            if r.repo.name.lower() == name.lower():
                return r
        raise ConfigError(f"repo {name!r} is not configured or not enabled")

    def startup_cleanup(self):
        """At service start: remove job containers a killed bot left behind, but only if the lock is free right now.
        It never waits (the first cycle must not stall behind another job); every job also cleans up under its own lock."""
        for r in self.repos:
            r.recover_markers()
        lock = Locks(self.host).try_acquire()
        if lock is None:
            self.out("startup cleanup skipped: the heavy lock is busy (each job cleans up under its own lock)")
            return
        try:
            Sandbox(self.host, "startup", lambda s: None).cleanup_stale()
        finally:
            lock.close()

    def run_once(self):
        n = 0
        for r in self.repos:
            try:
                r.state = State(r.paths.state_file)
                n += r.run_once()
            except Exception as e:
                self.out(f"{r.repo.name}: cycle failed: {type(e).__name__}: {trim(str(e), 200)}")
        return n

    def status(self):
        for r in self.repos:
            r.show_status()
