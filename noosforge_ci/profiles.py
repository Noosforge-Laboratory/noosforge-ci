"""Built-in profiles: used when a repository has no .noosforge-ci.toml on its default branch.

`noospire` reproduces the jobs of the old tools/local-ci bot (commit c92259f of noospire) exactly: same images,
commands and limits, same status contexts (with context_prefix "local-ci": local-ci/dash and local-ci/runner).
tests/test_parity.py runs both bots side by side and compares the Docker calls and the statuses.
"""
from __future__ import annotations

from .jobfile import JobSet, JobSpec, NoteRules, Step, NODE_IMAGE, PYTHON_IMAGE

DASH_STEPS = (
    "npm ci --no-audit --no-fund",
    "npm run typecheck",
    "npx vitest run",
    "npx vitest run --config vitest.node.config.ts",
    "npm run build && npm run build:admin",
)
# Deviation from ci.yml, kept from the old bot: the laptop shares 7 GB of RAM with the live app.
VITEST_REWRITE = (r"\bnpx vitest run\b", "npx vitest run --maxWorkers=2")

RUNNER_INSTALL = "pip install --no-cache-dir --target /ci/work/.ci-pydeps -r runner/requirements.txt -r /ci/pins/pins.txt"
RUNNER_TEST = "PYTHONPATH=/ci/work/.ci-pydeps python -m pytest runner/tests -q -p no:cacheprovider"


def noospire() -> JobSet:
    dash = JobSpec(
        name="dash", label="dash", image=NODE_IMAGE, workdir="apps/dash",
        steps=tuple(Step(run=c, network="egress" if c == DASH_STEPS[0] else "none", rewrites=(VITEST_REWRITE,))
                    for c in DASH_STEPS))
    runner = JobSpec(
        name="runner", label="runner", image=PYTHON_IMAGE, workdir=".",
        steps=(Step(run=RUNNER_INSTALL, network="egress", title="pip install", mounts=("pins",)),
               Step(run=RUNNER_TEST, network="none", title="pytest runner/tests", mounts=("python3_shim",))),
        if_exists="runner/requirements.txt", if_exists_text="no runner/ in this commit, skipped",
        pins_from="backend/requirements-dev.txt", success_text="pytest runner/tests")
    return JobSet(
        source="profile:noospire", jobs=[dash, runner], release=None,
        paths_ignore=("docs/**", "*.md"),
        notes=NoteRules(ci_config_paths=(".github/workflows/ci.yml",), ci_config_prefixes=("tools/local-ci/",),
                        basename_patterns=("package.json", "package-lock.json", "vitest*.config.*", "tsconfig*.json"),
                        path_patterns=("runner/requirements*.txt",)))


PROFILES = {"noospire": noospire}


def profile(name: str):
    return PROFILES[name]() if name in PROFILES else None
