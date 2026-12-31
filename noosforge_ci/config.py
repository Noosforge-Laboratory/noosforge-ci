"""Host configuration (~/.config/noosforge-ci/config.toml): strict parsing and validation."""
from __future__ import annotations

import os
import re
import socket
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

HOME = Path(os.environ.get("HOME", "/nonexistent"))
HERE = Path(__file__).resolve().parent
DATA_SRC = HERE / "data"

DEFAULT_CONFIG = HOME / ".config/noosforge-ci/config.toml"
DEFAULT_DATA_DIR = HOME / ".local/share/noosforge-ci"
DEFAULT_TMPDIR = HOME / ".cache/tmp"
DEFAULT_LOCK = HOME / ".cache/tmp/noospire-heavy.lock"
# alpine + nftables (the image the live app's egress sidecar uses); referenced by image id.
EGRESS_IMAGE = "sha256:37d43be9e7e4863e6b0966e07df723b69c956fea985d258f0c38b00707e53324"
REGISTRY_HOSTS = ("registry.npmjs.org", "pypi.org", "files.pythonhosted.org")
STEP_TIMEOUT = 45 * 60
JOB_TIMEOUT = 90 * 60

# The running bot (noospire tools/local-ci) owns these. This project never reads, writes or even creates them.
FORBIDDEN_DIRS = (HOME / ".local/share/noospire/local-ci", HOME / ".cache/noospire-ci")

REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
PREFIX_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+")
MEM_RE = re.compile(r"(\d{1,6})([mMgG])")
BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,100}")

CHAT_RE = re.compile(r"-?\d{1,20}|@[A-Za-z0-9_]{4,64}")


class ConfigError(ValueError):
    pass


def mem_mb(s: str) -> int:
    m = MEM_RE.fullmatch(s)
    if not m:
        raise ConfigError(f"bad memory size {s!r} (use e.g. 2560m or 4g)")
    n = int(m.group(1))
    return n * 1024 if m.group(2) in "gG" else n


def check_keys(table, allowed, where):
    if not isinstance(table, dict):
        raise ConfigError(f"{where}: must be a table")
    extra = sorted(set(table) - set(allowed))
    if extra:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(extra)} (allowed: {', '.join(sorted(allowed))})")


def want(table, key, typ, default, where, *, lo=None, hi=None):
    v = table.get(key, default)
    if typ is float and isinstance(v, int) and not isinstance(v, bool):
        v = float(v)
    if not isinstance(v, typ) or (typ is int and isinstance(v, bool)):
        raise ConfigError(f"{where}.{key}: expected {typ.__name__}, got {type(v).__name__}")
    if lo is not None and v < lo:
        raise ConfigError(f"{where}.{key}: must be >= {lo}")
    if hi is not None and v > hi:
        raise ConfigError(f"{where}.{key}: must be <= {hi}")
    return v


def want_strlist(table, key, default, where, rx=None):
    v = table.get(key, list(default))
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        raise ConfigError(f"{where}.{key}: expected a list of non-empty strings")
    if rx:
        for x in v:
            if not rx.fullmatch(x):
                raise ConfigError(f"{where}.{key}: bad value {x!r}")
    return tuple(v)


def expand(p: str) -> Path:
    return Path(os.path.expanduser(p))


def inside(path: Path, root: Path) -> bool:
    a, b = Path(os.path.abspath(path)), Path(os.path.abspath(root))
    return a == b or b in a.parents


@dataclass
class AppCfg:
    app_id: int
    private_key_file: Path           # only the PATH is held; the bot never reads, logs, copies or prints the file
    api_url: str = "https://api.github.com"

    def __repr__(self):              # never show the path in logs
        return f"AppCfg(app_id={self.app_id}, private_key_file=<configured>)"


@dataclass
class NotifyCfg:
    """Where to say that a check turned red or is green again. Only file paths are held here, never the secrets."""
    telegram_token_file: Path | None = None
    telegram_chat: str = ""
    webhook_url_file: Path | None = None
    webhook_format: str = "json"     # json | discord | slack
    pull_requests: bool = False      # also tell about PRs, not only the default branch
    post: object = None              # set by parse_config; tests put a fake here

    def __repr__(self):
        return "NotifyCfg(<configured>)"


@dataclass
class RepoCfg:
    name: str                        # owner/repo
    context_prefix: str = "noosforge-ci"
    profile: str = "none"            # built-in fallback when the repo has no .noosforge-ci.toml: none | noospire
    comment: bool = False            # optional single PR summary comment, OFF by default
    allow_authors: tuple = ("dependabot[bot]",)   # besides OWNER/MEMBER/COLLABORATOR(with write access)
    default_branch: str = "main"
    enabled: bool = True
    job_file: Path | None = None     # job file on this machine, used when the repo has no .noosforge-ci.toml
    reuse_hours: int = 24            # a pass counts this long for another commit with the same files; 0: always run again
    fetch_url: str | None = None     # tests only

    @property
    def slug(self):
        return self.name.replace("/", "__")


@dataclass
class RepoPaths:
    root: Path
    @property
    def state_file(self): return self.root / "state.json"
    @property
    def log_dir(self): return self.root / "logs"
    @property
    def plan_dir(self): return self.root / "plans"
    @property
    def mirror(self): return self.root / "mirror.git"
    @property
    def work_dir(self): return self.root / "work"


@dataclass
class Host:
    repos: list = field(default_factory=list)
    gh: list = field(default_factory=lambda: ["gh"])
    docker: list = field(default_factory=lambda: ["docker", "--context", "default"])
    git: str = "git"
    data_dir: Path = DEFAULT_DATA_DIR
    tmpdir: str = str(DEFAULT_TMPDIR)
    interval: int = 120
    log_days: int = 14
    serve_port: int = 8765
    # limits: defaults for every job AND the maximum a repo's job file may ask for
    memory: str = "2560m"
    cpus: str = "2"
    pids: int = 2048
    step_timeout: int = STEP_TIMEOUT
    job_timeout: int = JOB_TIMEOUT            # whole job, lock wait excluded
    # gates
    lock_file: Path = DEFAULT_LOCK
    lock_wait: int = 3600
    mem_need_mb: int = 1200
    mem_wait_max: int = 1200
    mem_poll: float = 60.0
    min_free_gb: float = 8.0
    kill_free_gb: float = 5.0
    min_free_inodes: int = 200_000
    kill_free_inodes: int = 100_000
    sample_interval: float = 2.0
    # egress
    egress_image: str = EGRESS_IMAGE
    egress_script: Path = DATA_SRC / "egress.sh"
    egress_hosts: tuple = REGISTRY_HOSTS
    bridge_probe: str = "172.17.0.1:22"
    allow_unpinned_images: bool = False
    probe_image: str = "node@sha256:94e2ee3f505eff24c7ce2b866a6df9285f9652c42c9beefd1070ec3effc13e1f"   # needs bash
    git_helper: str = "!gh auth git-credential"
    app: AppCfg | None = None
    notify: NotifyCfg | None = None
    # test hooks
    inodes_free: object = None
    disk_free: object = None
    mem_available: object = None
    resolver: object = None

    # ---- hooks with real defaults
    def free_bytes(self, path):
        if self.disk_free:
            return self.disk_free(path)
        v = os.statvfs(path)
        return v.f_bavail * v.f_frsize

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

    def stat_path(self):
        p = Path(self.data_dir)
        while not p.exists() and p != p.parent:
            p = p.parent
        return p

    def paths(self, repo: RepoCfg) -> RepoPaths:
        return RepoPaths(Path(self.data_dir) / "repos" / repo.slug)

    def repo(self, name):
        for r in self.repos:
            if r.name.lower() == name.lower():
                return r
        raise ConfigError(f"repo {name!r} is not in the config")


def parse_notify(n) -> NotifyCfg:
    from .notify import post_json                # notify imports this module
    where = "[notify]"
    check_keys(n, {"telegram_token_file", "telegram_chat", "webhook_url_file", "webhook_format", "pull_requests"}, where)
    files = {}
    for key in ("telegram_token_file", "webhook_url_file"):
        files[key] = expand(want(n, key, str, "", where)) if key in n else None
        if files[key] and not files[key].is_absolute():
            raise ConfigError(f"{where}.{key}: expected an absolute path or one that starts with ~/")
    chat = want(n, "telegram_chat", str, "", where)
    if chat and not CHAT_RE.fullmatch(chat):
        raise ConfigError(f"{where}.telegram_chat: expected a chat number in quotes or @channelname")
    if bool(files["telegram_token_file"]) != bool(chat):
        raise ConfigError(f"{where}: telegram_token_file and telegram_chat go together")
    if not any(files.values()):
        raise ConfigError(f"{where}: set telegram_token_file with telegram_chat, or webhook_url_file")
    form = want(n, "webhook_format", str, "json", where)
    if form not in ("json", "discord", "slack"):
        raise ConfigError(f"{where}.webhook_format: must be 'json', 'discord' or 'slack'")
    return NotifyCfg(files["telegram_token_file"], chat, files["webhook_url_file"], form,
                     want(n, "pull_requests", bool, False, where), post_json)


def parse_config(text: str, *, base: Host | None = None) -> Host:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"config is not valid TOML: {e}")
    check_keys(raw, {"bot", "limits", "gates", "egress", "serve", "github_app", "notify", "repo"}, "config")
    h = base or Host()

    b = raw.get("bot", {})
    check_keys(b, {"data_dir", "tmpdir", "interval", "log_days", "gh", "docker", "git"}, "[bot]")
    if "data_dir" in b:
        h.data_dir = expand(want(b, "data_dir", str, "", "[bot]"))
    if "tmpdir" in b:
        h.tmpdir = str(expand(want(b, "tmpdir", str, "", "[bot]")))
    h.interval = want(b, "interval", int, h.interval, "[bot]", lo=30, hi=86400)
    h.log_days = want(b, "log_days", int, h.log_days, "[bot]", lo=1, hi=365)
    for key in ("gh", "docker"):
        if key in b:
            h_val = want_strlist(b, key, (), "[bot]")
            if not h_val:
                raise ConfigError(f"[bot].{key}: must not be empty")
            setattr(h, key, list(h_val))
    if "git" in b:
        h.git = want(b, "git", str, "git", "[bot]")

    l = raw.get("limits", {})
    check_keys(l, {"memory", "cpus", "pids", "step_timeout", "job_timeout"}, "[limits]")
    h.memory = want(l, "memory", str, h.memory, "[limits]")
    mem_mb(h.memory)
    h.cpus = str(l.get("cpus", h.cpus))
    try:
        if not 0.1 <= float(h.cpus) <= 64:
            raise ValueError
    except ValueError:
        raise ConfigError("[limits].cpus: expected a number between 0.1 and 64")
    h.pids = want(l, "pids", int, h.pids, "[limits]", lo=64, hi=65536)
    h.step_timeout = want(l, "step_timeout", int, h.step_timeout, "[limits]", lo=30, hi=6 * 3600)
    h.job_timeout = want(l, "job_timeout", int, h.job_timeout, "[limits]", lo=60, hi=12 * 3600)
    if h.step_timeout > h.job_timeout:
        raise ConfigError("[limits]: step_timeout must not exceed job_timeout")

    g = raw.get("gates", {})
    check_keys(g, {"lock_file", "lock_wait", "mem_need_mb", "mem_wait_max", "mem_poll", "min_free_gb", "kill_free_gb",
                   "min_free_inodes", "kill_free_inodes"}, "[gates]")
    if "lock_file" in g:
        h.lock_file = expand(want(g, "lock_file", str, "", "[gates]"))
    h.lock_wait = want(g, "lock_wait", int, h.lock_wait, "[gates]", lo=1, hi=86400)
    h.mem_need_mb = want(g, "mem_need_mb", int, h.mem_need_mb, "[gates]", lo=256, hi=65536)
    h.mem_wait_max = want(g, "mem_wait_max", int, h.mem_wait_max, "[gates]", lo=0, hi=86400)
    h.mem_poll = want(g, "mem_poll", float, h.mem_poll, "[gates]", lo=1)
    h.min_free_gb = want(g, "min_free_gb", float, h.min_free_gb, "[gates]", lo=1)
    h.kill_free_gb = want(g, "kill_free_gb", float, h.kill_free_gb, "[gates]", lo=0.5)
    h.min_free_inodes = want(g, "min_free_inodes", int, h.min_free_inodes, "[gates]", lo=1000)
    h.kill_free_inodes = want(g, "kill_free_inodes", int, h.kill_free_inodes, "[gates]", lo=1000)
    if h.kill_free_gb >= h.min_free_gb or h.kill_free_inodes >= h.min_free_inodes:
        raise ConfigError("[gates]: the kill thresholds must be below the start thresholds")

    e = raw.get("egress", {})
    check_keys(e, {"image", "hosts", "bridge_probe", "allow_unpinned_images", "probe_image"}, "[egress]")
    h.egress_image = want(e, "image", str, h.egress_image, "[egress]")
    h.egress_hosts = want_strlist(e, "hosts", h.egress_hosts, "[egress]", HOST_RE)
    if not h.egress_hosts:
        raise ConfigError("[egress].hosts: must not be empty")
    h.bridge_probe = want(e, "bridge_probe", str, h.bridge_probe, "[egress]")
    if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}:\d{1,5}", h.bridge_probe):
        raise ConfigError("[egress].bridge_probe: expected ADDRESS:PORT")
    h.allow_unpinned_images = want(e, "allow_unpinned_images", bool, False, "[egress]")
    h.probe_image = want(e, "probe_image", str, h.probe_image, "[egress]")

    s = raw.get("serve", {})
    check_keys(s, {"port"}, "[serve]")          # the host is not configurable: 127.0.0.1 only
    h.serve_port = want(s, "port", int, h.serve_port, "[serve]", lo=1024, hi=65535)

    if "github_app" in raw:
        a = raw["github_app"]
        check_keys(a, {"app_id", "private_key_file", "api_url"}, "[github_app]")
        if "app_id" not in a or "private_key_file" not in a:
            raise ConfigError("[github_app]: app_id and private_key_file are both required")
        api = want(a, "api_url", str, "https://api.github.com", "[github_app]")
        if not api.startswith("https://"):
            raise ConfigError("[github_app].api_url: must be https")
        h.app = AppCfg(want(a, "app_id", int, 0, "[github_app]", lo=1),
                       expand(want(a, "private_key_file", str, "", "[github_app]")), api.rstrip("/"))

    if "notify" in raw:
        h.notify = parse_notify(raw["notify"])

    repos = raw.get("repo", [])
    if not isinstance(repos, list):
        raise ConfigError("repo: use [[repo]] tables")
    seen = set()
    h.repos = []
    for i, r in enumerate(repos):
        where = f"[[repo]] #{i + 1}"
        check_keys(r, {"name", "context_prefix", "profile", "comment", "allow_authors", "default_branch", "enabled",
                       "job_file", "reuse_hours"}, where)
        name = want(r, "name", str, "", where)
        if not REPO_RE.fullmatch(name):
            raise ConfigError(f"{where}.name: expected owner/repo, got {name!r}")
        if name.lower() in seen:
            raise ConfigError(f"{where}: repo {name} listed twice")
        seen.add(name.lower())
        prefix = want(r, "context_prefix", str, "noosforge-ci", where)
        if not PREFIX_RE.fullmatch(prefix):
            raise ConfigError(f"{where}.context_prefix: bad value {prefix!r}")
        profile = want(r, "profile", str, "none", where)
        if profile not in ("none", "noospire"):
            raise ConfigError(f"{where}.profile: must be 'none' or 'noospire'")
        branch = want(r, "default_branch", str, "main", where)
        if not BRANCH_RE.fullmatch(branch) or ".." in branch:
            raise ConfigError(f"{where}.default_branch: bad value {branch!r}")
        reuse_hours = want(r, "reuse_hours", int, 24, where)
        if not 0 <= reuse_hours <= 168:
            raise ConfigError(f"{where}.reuse_hours: expected 0 (off) to 168")
        job_file = None
        if "job_file" in r:
            job_file = expand(want(r, "job_file", str, "", where))
            if not job_file.is_absolute():
                raise ConfigError(f"{where}.job_file: expected an absolute path or one that starts with ~/")
            if profile != "none":
                raise ConfigError(f"{where}: use either profile or job_file, not both")
        h.repos.append(RepoCfg(
            name=name, context_prefix=prefix, profile=profile,
            comment=want(r, "comment", bool, False, where),
            allow_authors=want_strlist(r, "allow_authors", ("dependabot[bot]",), where),
            default_branch=branch, enabled=want(r, "enabled", bool, True, where), job_file=job_file,
            reuse_hours=reuse_hours))
    for bad in FORBIDDEN_DIRS:
        if inside(h.data_dir, bad) or inside(bad, h.data_dir):
            raise ConfigError(f"data_dir must not overlap {bad} (that belongs to the old noospire local-ci bot)")
    return h


def load_config(path: Path | None = None) -> Host:
    p = Path(path) if path else DEFAULT_CONFIG
    try:
        text = p.read_text()
    except OSError as e:
        raise ConfigError(f"cannot read config {p}: {e}")
    return parse_config(text)
