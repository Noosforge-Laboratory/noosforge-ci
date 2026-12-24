"""release-check: build the artifacts of main and write a deploy PLAN. It never deploys anything.

Nothing in this module (or anywhere in noosforge-ci) calls a deploy, push, publish or restart command. The plan says
which parts changed, which migrations are new and which rollback names to use; a human deploys, with approval.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from pathlib import Path

from .jobfile import ReleaseSpec, match_any, glob_re
from .util import now, trim

MAX_ARTIFACTS = 200
MAX_HASH_BYTES = 512 * 2**20
SKIP_DIRS = {".git", "node_modules", ".ci-pydeps"}


def list_artifacts(worktree: Path, workdir: str, globs):
    """(artifacts, error). The artifact root must be a real directory inside the worktree: a symlinked root, or one
    that resolves outside it, is refused (PR code could otherwise make the bot hash and list host files)."""
    out = []
    if not globs:
        return out, None
    root = worktree if workdir == "." else worktree / workdir
    if os.path.islink(root) or any(os.path.islink(p) for p in _parents_inside(root, worktree)):
        return [], "artifact root is a symlink: refused"
    if not root.is_dir():
        return out, None
    if not Path(os.path.realpath(root)).is_relative_to(Path(os.path.realpath(worktree))):
        return [], "artifact root resolves outside the work tree: refused"
    rx = [glob_re(g) for g in globs]
    for dp, dns, fns in os.walk(root, followlinks=False):
        dns[:] = [d for d in dns if d not in SKIP_DIRS and not os.path.islink(os.path.join(dp, d))]
        for fn in fns:
            p = Path(dp) / fn
            rel = p.relative_to(root).as_posix()
            if not any(r.fullmatch(rel) for r in rx):
                continue
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue                       # symlinks, devices: never followed
            entry = {"path": rel, "bytes": st.st_size}
            if st.st_size <= MAX_HASH_BYTES:
                h = hashlib.sha256()
                try:
                    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
                except OSError:
                    continue
                with os.fdopen(fd, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                entry["sha256"] = h.hexdigest()
            out.append(entry)
            if len(out) >= MAX_ARTIFACTS:
                return sorted(out, key=lambda e: e["path"]), None
    return sorted(out, key=lambda e: e["path"]), None


def _parents_inside(root: Path, worktree: Path):
    p = root
    while p != worktree and worktree in p.parents:
        yield p
        p = p.parent


def build_plan(*, repo: str, sha: str, base: str | None, spec: ReleaseSpec, changed: list, tree: list,
               build_state: str, build_desc: str, artifacts: list, date: str | None = None,
               artifacts_error: str | None = None) -> dict:
    date = date or time.strftime("%Y-%m-%d")
    parts = {}
    for name, globs in spec.parts.items():
        files = sorted(f for f in changed if match_any(f, globs))
        parts[name] = {"changed": bool(files), "files": files[:50], "file_count": len(files)}
    changed_parts = [n for n, v in parts.items() if v["changed"]]
    mig = {"new": [], "total": 0, "latest": None}
    if spec.migrations_glob:
        rx = glob_re(spec.migrations_glob)
        allm = sorted(f for f in tree if rx.fullmatch(f))
        mig = {"new": sorted(f for f in changed if rx.fullmatch(f) and f in set(allm)), "total": len(allm),
               "latest": allm[-1] if allm else None}
    rollback = {n: f"{spec.rollback_prefix}-{date}-{sha[:8]}-{n}" for n in changed_parts}
    return {
        "repo": repo, "sha": sha, "base": base, "generated_at": now(),
        "build": {"state": build_state, "description": build_desc},
        "parts": parts, "changed_parts": changed_parts, "migrations": mig,
        "rollback_names": rollback, "artifacts": artifacts, "artifacts_error": artifacts_error,
        "deploys_nothing": True,
        "note": "This is a plan only. noosforge-ci never deploys; production deploys are manual and need the owner's approval.",
    }


def plan_status(plan: dict):
    """(state, description) for the `<prefix>/release` status."""
    if plan["build"]["state"] != "success":
        return "failure", f"release build failed: {plan['build']['description']}"
    if plan.get("artifacts_error"):
        return "failure", f"release plan: {plan['artifacts_error']}"
    cp = plan["changed_parts"]
    mig = len(plan["migrations"]["new"])
    what = (", ".join(cp) + " changed") if cp else "no deployable change"
    extra = f"; {mig} new migration{'s' if mig != 1 else ''}" if plan["migrations"]["total"] or mig else ""
    return "success", f"release plan: {what}{extra}; nothing deployed (manual, owner approval)"


def write_plan(plan_dir: Path, plan: dict):
    plan_dir.mkdir(parents=True, exist_ok=True)
    p = plan_dir / f"{plan['sha']}.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(plan, indent=1, sort_keys=True))
    os.replace(tmp, p)
    return p
