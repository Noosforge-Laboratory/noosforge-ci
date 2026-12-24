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
    root = worktree if workdir == "." else worktree / workdir
    out = []
    if not globs or not root.is_dir():
        return out
    rx = [glob_re(g) for g in globs]
    for dp, dns, fns in os.walk(root, followlinks=False):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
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
                with open(p, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                entry["sha256"] = h.hexdigest()
            out.append(entry)
            if len(out) >= MAX_ARTIFACTS:
                return sorted(out, key=lambda e: e["path"])
    return sorted(out, key=lambda e: e["path"])


def build_plan(*, repo: str, sha: str, base: str | None, spec: ReleaseSpec, changed: list, tree: list,
               build_state: str, build_desc: str, artifacts: list, date: str | None = None) -> dict:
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
        "rollback_names": rollback, "artifacts": artifacts,
        "deploys_nothing": True,
        "note": "This is a plan only. noosforge-ci never deploys; production deploys are manual and need the owner's approval.",
    }


def plan_status(plan: dict):
    """(state, description) for the `<prefix>/release` status."""
    if plan["build"]["state"] != "success":
        return "failure", f"release build failed: {plan['build']['description']}"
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
