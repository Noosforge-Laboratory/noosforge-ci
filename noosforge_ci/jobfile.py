"""Jobs: the `.noosforge-ci.toml` format (strictly validated) and the built-in profiles.

The job file is always read from the repository's default branch (a git object), never from the PR under test, so
a PR cannot change which checks run for itself.
"""
from __future__ import annotations

import datetime
import fnmatch
import re
import tomllib
from dataclasses import dataclass, field

from .config import Host, ConfigError, check_keys, want, want_strlist, mem_mb, PREFIX_RE

JOBFILE = ".noosforge-ci.toml"

# Pinned by digest (the same pins the noospire bot uses). Update deliberately (see README).
NODE_IMAGE = "node@sha256:94e2ee3f505eff24c7ce2b866a6df9285f9652c42c9beefd1070ec3effc13e1f"  # node:24-bookworm
# The non-slim image: it ships git, which the runner tests call (the slim one does not).
PYTHON_IMAGE = "python@sha256:1881c05f01b230414fa4b1fc23f0ac4890a34d1ebdfddbf8e06324dc0bf02ff3"  # python:3.12-bookworm

JOB_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
IMAGE_RE = re.compile(r"[a-z0-9][a-z0-9._/-]{0,120}(?::[A-Za-z0-9._-]{1,128})?(?:@sha256:[0-9a-f]{64})?")
DIGEST_RE = re.compile(r".+@sha256:[0-9a-f]{64}")
WORKDIR_RE = re.compile(r"(?!/)(?!.*(?:^|/)\.\.(?:/|$))[A-Za-z0-9._/-]{1,200}")
VARIANT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,15}")
MAX_VARIANTS = 8
PART_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
SCHEDULE_RE = re.compile(rf"(daily|{'|'.join(DAYS)}) ([01]\d|2[0-3]):([0-5]\d)")
DEPLOY_WORDS = re.compile(r"\b(deploy|wrangler|kubectl|terraform|ansible|helm|rsync|scp|ssh|systemctl)\b|docker\s+(push|compose|stack|service)|git\s+push|npm\s+publish|twine\s+upload",
                          re.I)


@dataclass(frozen=True)
class Step:
    run: str
    network: str = "none"              # "none" | "egress"
    title: str = ""                    # shown in failure statuses (default: the command)
    mounts: tuple = ()                 # built-in profiles only: names of host-prepared read-only mounts
    rewrites: tuple = ()               # built-in profiles only: (regex, replacement) applied to the command


@dataclass
class ReleaseSpec:
    image: str
    steps: tuple = ()
    workdir: str = "."
    timeout: int | None = None
    memory: str | None = None
    cpus: str | None = None
    parts: dict = field(default_factory=dict)         # part name -> tuple of globs
    migrations_glob: str | None = None
    artifacts: tuple = ()                             # globs (relative to workdir) listed in the plan after the build
    rollback_prefix: str = "rollback"
    paths_ignore: tuple = ()


@dataclass
class JobSpec:
    name: str
    image: str
    steps: tuple
    workdir: str = "."
    paths: tuple = ()                  # run only if a changed file matches (empty: always)
    paths_ignore: tuple = ()           # skip (success) if every changed file matches
    timeout: int | None = None         # per step, seconds; None: host default
    memory: str | None = None
    cpus: str | None = None
    schedule: str | None = None        # "daily 03:00" or "mon 03:00", this machine's time: also run then, on the default branch
    group: str = ""                    # the name in the job file, when this is one variant of a matrix
    only_scheduled: bool = False       # run at that time only, not for commits and PRs
    # built-in profile extras
    if_exists: str | None = None       # skip with success when this path is absent from the commit
    if_exists_text: str = "skipped"
    pins_from: str | None = None       # requirement pins read from git objects, handed to the job as a file
    success_text: str | None = None    # "<text> passed (counts)" instead of "all N steps passed"
    label: str = ""                    # log label ("dash" -> "dash 1/5")


@dataclass
class NoteRules:
    """What makes a status say 'PR edits ...' (a PR can still change what its own checks do)."""
    ci_config_paths: tuple = (JOBFILE,)
    ci_config_prefixes: tuple = ()
    basename_patterns: tuple = ()
    path_patterns: tuple = ()


@dataclass
class JobSet:
    source: str                        # "jobfile" | "host" | "profile:<name>"
    jobs: list
    release: ReleaseSpec | None = None
    notes: NoteRules = field(default_factory=NoteRules)
    paths_ignore: tuple = ()           # set-wide docs-only rule


# ------------------------------------------------------------------ globs

def glob_re(pat: str):
    out, i = "", 0
    while i < len(pat):
        c = pat[i]
        if pat.startswith("**/", i):
            out += "(?:.*/)?"; i += 3; continue
        if pat.startswith("**", i):
            out += ".*"; i += 2; continue
        if c == "*":
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        else:
            out += re.escape(c)
        i += 1
    return re.compile(out)


def match_any(path: str, pats) -> bool:
    return any(glob_re(p).fullmatch(path) for p in pats)


def skip_by_paths(files, paths_ignore) -> bool:
    """True when every changed file matches an ignore pattern (GitHub `paths-ignore` rule)."""
    files = [f for f in files if f]
    return bool(paths_ignore) and bool(files) and all(match_any(f, paths_ignore) for f in files)


def last_slot(schedule: str, now: datetime.datetime) -> float:
    """The latest time at or before `now` when the schedule was due (both in this machine's time)."""
    day, hour, minute = SCHEDULE_RE.fullmatch(schedule).groups()
    for back in range(8):
        t = datetime.datetime.combine(now.date() - datetime.timedelta(back), datetime.time(int(hour), int(minute)))
        if t <= now and day in ("daily", DAYS[t.weekday()]):
            return t.timestamp()
    raise AssertionError("a week has every day")


def job_selected(files, job: JobSpec) -> bool:
    if not job.paths or "." in files:
        return True
    return any(match_any(f, job.paths) for f in files)


def change_note(files, kind, rules: NoteRules) -> str:
    parts = []
    if kind != "main" and any(f in rules.ci_config_paths or f.startswith(rules.ci_config_prefixes) for f in files):
        parts.append("main's CI steps used, PR edits CI config")
    if kind != "main":
        names = sorted({f.rsplit("/", 1)[-1] if not any(fnmatch.fnmatch(f, p) for p in rules.path_patterns) else f
                        for f in files
                        if any(fnmatch.fnmatch(f.rsplit("/", 1)[-1], pat) for pat in rules.basename_patterns)
                        or any(fnmatch.fnmatch(f, p) for p in rules.path_patterns)})
        if names:
            parts.append("PR edits " + ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else ""))
    return "[" + "; ".join(parts) + "] " if parts else ""


# ------------------------------------------------------------------ parsing

JOB_KEYS = {"image", "commands", "workdir", "paths", "paths_ignore", "network", "timeout", "memory", "cpus", "schedule",
            "only_scheduled", "matrix"}
RELEASE_KEYS = {"image", "commands", "workdir", "network", "timeout", "memory", "cpus", "parts", "migrations_glob",
                "artifacts", "rollback_prefix", "paths_ignore"}
TOP_KEYS = {"version", "watch", "paths_ignore", "job", "release"}


def _globs(v, where):
    if not isinstance(v, list) or not all(isinstance(x, str) and x and not x.startswith("/") and ".." not in x.split("/") for x in v):
        raise ConfigError(f"{where}: expected a list of relative glob strings")
    return tuple(v)


def _steps(table, where, default_net):
    cmds = table.get("commands")
    if not isinstance(cmds, list) or not cmds:
        raise ConfigError(f"{where}.commands: expected a non-empty list")
    net_default = want(table, "network", str, default_net, where)
    if net_default not in ("none", "egress"):
        raise ConfigError(f"{where}.network: must be 'none' or 'egress'")
    steps = []
    for i, c in enumerate(cmds, 1):
        if isinstance(c, str):
            run, net = c, net_default
        elif isinstance(c, dict):
            check_keys(c, {"run", "network"}, f"{where}.commands[{i}]")
            run = c.get("run")
            net = c.get("network", net_default)
        else:
            raise ConfigError(f"{where}.commands[{i}]: expected a string or {{ run, network }}")
        if not isinstance(run, str) or not run.strip() or len(run) > 2000 or "\x00" in run:
            raise ConfigError(f"{where}.commands[{i}]: empty or too long command")
        if net not in ("none", "egress"):
            raise ConfigError(f"{where}.commands[{i}].network: must be 'none' or 'egress'")
        steps.append(Step(run=run.strip(), network=net))
    return tuple(steps)


def _common(table, where, host: Host, *, release=False):
    image = want(table, "image", str, "", where)
    if not image or not IMAGE_RE.fullmatch(image):
        raise ConfigError(f"{where}.image: missing or malformed")
    if not host.allow_unpinned_images and not DIGEST_RE.fullmatch(image):
        raise ConfigError(f"{where}.image: must be pinned by digest (name@sha256:...), got {image!r}")
    workdir = want(table, "workdir", str, ".", where)
    if workdir != "." and not WORKDIR_RE.fullmatch(workdir):
        raise ConfigError(f"{where}.workdir: must be a relative path inside the repository")
    timeout = table.get("timeout")
    if timeout is not None:
        timeout = want(table, "timeout", int, 0, where, lo=30)
        if timeout > host.step_timeout:
            raise ConfigError(f"{where}.timeout: {timeout}s exceeds the host limit of {host.step_timeout}s")
    memory = table.get("memory")
    if memory is not None:
        memory = want(table, "memory", str, "", where)
        if mem_mb(memory) > mem_mb(host.memory):
            raise ConfigError(f"{where}.memory: {memory} exceeds the host limit of {host.memory}")
    cpus = table.get("cpus")
    if cpus is not None:
        try:
            ok = 0.1 <= float(cpus) <= float(host.cpus)
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise ConfigError(f"{where}.cpus: must be a number between 0.1 and the host limit of {host.cpus}")
        cpus = str(cpus)
    return image, workdir, timeout, memory, cpus


def _variants(name, table, where):
    """A matrix as [(job name, table of that job)]: a list of names, or a table of name -> image. In the commands, `{matrix}`
    stands for the variant's name (letters, digits, - and _ only, so it is safe in a shell)."""
    if "matrix" not in table:
        return [(name, table)]
    m = table["matrix"]
    if isinstance(m, dict):
        if "image" in table:
            raise ConfigError(f"{where}: give the image in the job or in the matrix, not in both")
        if not all(isinstance(i, str) for i in m.values()):
            raise ConfigError(f"{where}.matrix: expected name = \"image\"")
    elif not isinstance(m, list) or not all(isinstance(v, str) for v in m) or len(set(m)) != len(m):
        raise ConfigError(f"{where}.matrix: expected a list of different names or a table of name = \"image\"")
    if not 1 <= len(m) <= MAX_VARIANTS:
        raise ConfigError(f"{where}.matrix: expected 1 to {MAX_VARIANTS} variants")
    out = []
    for v in m:
        if not VARIANT_RE.fullmatch(v):
            raise ConfigError(f"{where}.matrix: names are lower-case letters, digits, - and _ (max 16), got {v!r}")
        t = {k: x for k, x in table.items() if k != "matrix"}
        if isinstance(m, dict):
            t["image"] = m[v]
        if isinstance(t.get("commands"), list):
            t["commands"] = [c.replace("{matrix}", v) if isinstance(c, str) else
                             {**c, "run": c["run"].replace("{matrix}", v)} if isinstance(c, dict) and isinstance(c.get("run"), str) else c
                             for c in t["commands"]]
        out.append((f"{name}-{v}", t))
    return out


def read_host_jobfile(path, host: Host) -> JobSet:
    """The job file the owner keeps on this machine for a repository that has none. Statuses are public in public
    repositories, so messages name the file without its folder."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"cannot read the host job file {path.name}: {type(e).__name__}")
    js = parse_jobfile(text, host)
    js.source = "host"
    return js


def _job(name, group, t, where, host: Host) -> JobSpec:
    image, workdir, timeout, memory, cpus = _common(t, where, host)
    schedule = want(t, "schedule", str, "", where) or None
    if "schedule" in t and not (schedule and SCHEDULE_RE.fullmatch(schedule)):
        raise ConfigError(f"{where}.schedule: expected 'daily HH:MM' or a day such as 'mon HH:MM'")
    only_scheduled = want(t, "only_scheduled", bool, False, where)
    if only_scheduled and not schedule:
        raise ConfigError(f"{where}.only_scheduled: needs a schedule")
    return JobSpec(name=name, image=image, steps=_steps(t, where, "none"), workdir=workdir,
                   paths=_globs(t.get("paths", []), where + ".paths"),
                   paths_ignore=_globs(t.get("paths_ignore", []), where + ".paths_ignore"),
                   timeout=timeout, memory=memory, cpus=cpus, label=name, schedule=schedule,
                   only_scheduled=only_scheduled, group=group)


def parse_jobfile(text: str, host: Host) -> JobSet:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{JOBFILE} is not valid TOML: {e}")
    check_keys(raw, TOP_KEYS, JOBFILE)
    if raw.get("version", 1) != 1:
        raise ConfigError(f"{JOBFILE}: unsupported version {raw.get('version')!r}")
    jobs_raw = raw.get("job", {})
    if not isinstance(jobs_raw, dict):
        raise ConfigError(f"{JOBFILE}: use [job.<name>] tables")
    jobs = []
    for group, table in jobs_raw.items():
        where = f"[job.{group}]"
        if not JOB_NAME_RE.fullmatch(group):
            raise ConfigError(f"{where}: job names are lower-case letters, digits, - and _ (max 32)")
        if group == "release":
            raise ConfigError(f"{where}: 'release' is reserved for the [release] table")
        check_keys(table, JOB_KEYS, where)
        for name, t in _variants(group, table, where):
            if not JOB_NAME_RE.fullmatch(name):
                raise ConfigError(f"{where}.matrix: {name!r} is longer than 32 characters")
            if any(j.name == name for j in jobs) or (name != group and name in jobs_raw):
                raise ConfigError(f"{where}: two jobs are called {name!r}")
            jobs.append(_job(name, group, t, where, host))
    release = None
    if "release" in raw:
        t, where = raw["release"], "[release]"
        check_keys(t, RELEASE_KEYS, where)
        image, workdir, timeout, memory, cpus = _common(t, where, host, release=True)
        steps = _steps(t, where, "none")
        for s in steps:
            if DEPLOY_WORDS.search(s.run):
                raise ConfigError(f"{where}: release-check builds only; command looks like a deploy step: {s.run[:60]!r}")
        parts_raw = t.get("parts", {})
        if not isinstance(parts_raw, dict) or not parts_raw:
            raise ConfigError(f"{where}.parts: expected a table of part name -> glob list")
        parts = {}
        for pn, g in parts_raw.items():
            if not PART_RE.fullmatch(pn):
                raise ConfigError(f"{where}.parts: bad part name {pn!r}")
            parts[pn] = _globs(g, f"{where}.parts.{pn}")
        mg = t.get("migrations_glob")
        if mg is not None:
            mg = _globs([mg], where + ".migrations_glob")[0]
        rp = want(t, "rollback_prefix", str, "rollback", where)
        if not PREFIX_RE.fullmatch(rp):
            raise ConfigError(f"{where}.rollback_prefix: bad value")
        release = ReleaseSpec(image=image, steps=steps, workdir=workdir, timeout=timeout, memory=memory, cpus=cpus,
                              parts=parts, migrations_glob=mg, artifacts=_globs(t.get("artifacts", []), where + ".artifacts"),
                              rollback_prefix=rp, paths_ignore=_globs(t.get("paths_ignore", []), where + ".paths_ignore"))
    if not jobs and not release:
        raise ConfigError(f"{JOBFILE}: defines no [job.*] and no [release]")
    watch = _globs(raw.get("watch", []), "watch")
    notes = NoteRules(ci_config_paths=(JOBFILE,),
                      basename_patterns=tuple(p for p in watch if "/" not in p),
                      path_patterns=tuple(p for p in watch if "/" in p))
    return JobSet(source="jobfile", jobs=jobs, release=release, notes=notes,
                  paths_ignore=_globs(raw.get("paths_ignore", []), "paths_ignore"))
