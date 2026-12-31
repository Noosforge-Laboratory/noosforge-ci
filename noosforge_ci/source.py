"""Host-side git: a bot-owned bare mirror per repo and a fresh detached worktree per commit.

Every git call goes through run_git with an isolated environment: no global or system git config (so no git-lfs
filters, no stored credentials, no hooks), no prompts, and a credential helper only for `fetch`. Files the bot
needs from the repository are read from git objects, never from a checkout; symlinks are refused.
"""
from __future__ import annotations

from pathlib import Path

from .config import Host, RepoCfg, RepoPaths
from .util import sh, make_removable, remove_tree
import os

BASE_REF = "refs/ci/base"


def git_env(cfg: Host, fetch=False):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_LFS_SKIP_SMUDGE": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_ATTR_NOSYSTEM": "1",
           "TMPDIR": cfg.tmpdir, "HOME": os.environ.get("HOME", "/nonexistent") if fetch else "/nonexistent"}
    for k in ("XDG_CONFIG_HOME", "GH_CONFIG_DIR", "GH_HOST") if fetch else ():
        if k in os.environ:
            env[k] = os.environ[k]
    return env


def run_git(cfg: Host, repo: RepoCfg | None, args, *, git_dir=None, fetch=False, check=True, cwd=None, timeout=900):
    """THE way to run git on the host. Fixed -c flags; a fetch is the only call with a credential helper."""
    local = bool(repo and repo.fetch_url)          # a local path only in tests
    flags = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
             "-c", f"protocol.file.allow={'always' if local else 'never'}",
             "-c", "core.attributesFile=/dev/null", "-c", "credential.helper="]
    if fetch:
        flags += ["-c", "transfer.fsckObjects=true"]        # reject malformed objects from the remote
    if fetch and not local:
        flags += ["-c", f"credential.helper={cfg.git_helper}"]
    argv = [cfg.git, *flags, *(["--git-dir", str(git_dir)] if git_dir else []), *args]
    return sh(argv, env=git_env(cfg, fetch), timeout=timeout, check=check, cwd=cwd)


class Source:
    def __init__(self, cfg: Host, repo: RepoCfg, paths: RepoPaths):
        self.cfg, self.repo, self.paths = cfg, repo, paths

    def git(self, *args, check=True, cwd=None, fetch=False):
        return run_git(self.cfg, self.repo, args, git_dir=self.paths.mirror, fetch=fetch, check=check, cwd=cwd)

    def ensure(self):
        self.paths.root.mkdir(parents=True, exist_ok=True)
        self.paths.work_dir.mkdir(parents=True, exist_ok=True)
        if not (self.paths.mirror / "HEAD").exists():
            run_git(self.cfg, self.repo, ["init", "-q", "--bare", str(self.paths.mirror)])

    def fetch(self, pr_numbers):
        self.ensure()
        url = self.repo.fetch_url or f"https://github.com/{self.repo.name}.git"
        specs = [f"+refs/heads/{self.repo.default_branch}:{BASE_REF}"] + [f"+refs/pull/{n}/head:refs/ci/pr-{n}" for n in pr_numbers]
        self.git("fetch", "-q", "--no-tags", url, *specs, fetch=True)

    def has(self, sha):
        return self.git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0

    def tree(self, sha):
        """The id of the files of a commit: two commits with the same files have the same tree."""
        return self.git("rev-parse", "--verify", f"{sha}^{{tree}}").stdout.strip()

    def has_ref(self, ref):
        return self.git("rev-parse", "-q", "--verify", ref, check=False).returncode == 0

    MAX_RANGE_COMMITS = 300

    def is_ancestor(self, a, b):
        return self.git("merge-base", "--is-ancestor", a, b, check=False).returncode == 0

    def range_files(self, base, sha):
        """Union of the files touched by every commit in base..sha (so the range is docs-only only if each commit is).
        Returns None when the range is too long to walk."""
        revs = self.git("rev-list", "--max-count", str(self.MAX_RANGE_COMMITS + 1), f"{base}..{sha}").stdout.split()
        if len(revs) > self.MAX_RANGE_COMMITS:
            return None
        files = set()
        for r in revs:
            out = self.git("diff-tree", "--no-commit-id", "--no-renames", "--name-only", "-r", "-m", "-z", r, check=False).stdout
            files.update(f for f in out.split("\0") if f)
        return sorted(files)

    def changed_files(self, sha, kind, base=None, last_main=None):
        """Every path touched; --no-renames so both sides of a rename and every deletion count."""
        if base:
            r = self.git("diff", "--no-renames", "--name-only", "-z", f"{base}", sha, check=False)
            if r.returncode == 0:
                return [f for f in r.stdout.split("\0") if f]
        if kind == "main" and last_main and last_main != sha and self.has(last_main) and self.is_ancestor(last_main, sha):
            files = self.range_files(last_main, sha)
            if files is not None:
                return files
            r = self.git("diff", "--no-renames", "--name-only", "-z", last_main, sha)
            return [f for f in r.stdout.split("\0") if f] + ["."]     # "." matches no ignore pattern: run everything
        if kind.startswith("pr-") and self.has_ref(BASE_REF):
            r = self.git("diff", "--no-renames", "--name-only", "-z", f"{BASE_REF}...{sha}")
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

    def list_files(self, ref):
        return [f for f in self.git("ls-tree", "-r", "--name-only", "-z", ref).stdout.split("\0") if f]

    def add_worktree(self, sha):
        p = self.paths.work_dir / sha
        self.remove_worktree(sha)
        self.git("worktree", "add", "-q", "--detach", str(p), sha)
        return p

    def remove_worktree(self, sha):
        p = self.paths.work_dir / sha
        make_removable(p)
        self.git("worktree", "remove", "--force", str(p), check=False)
        remove_tree(p)
        self.git("worktree", "prune", check=False)
