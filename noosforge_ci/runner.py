"""Run one job (a JobSpec) inside the sandbox and turn the outcome into (state, description)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .config import DATA_SRC
from .jobfile import JobSpec, ReleaseSpec, Step
from .sandbox import Sandbox
from .util import count_summary, trim

PIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9,._-]+\])?==[A-Za-z0-9][A-Za-z0-9._!+-]*")


def parse_pins(text: str):
    """Pins from a requirements file: strictly `name==version` lines; `-r ...` and comments are skipped; anything else
    is refused (it never reaches a shell)."""
    pins = []
    for ln in text.splitlines():
        ln = ln.split(" #")[0].strip()
        if not ln or ln.startswith(("#", "-")):
            continue
        if not PIN_RE.fullmatch(ln):
            raise ValueError(f"unsupported requirement line: {trim(ln, 60)!r}")
        pins.append(ln)
    return pins


@dataclass
class JobCtx:
    src: object
    sha: str
    pins_dir: Path | None = None
    base_ref: str | None = None      # the default branch: a file that exists there but not at the head is an error


def spec_of_release(r: ReleaseSpec) -> JobSpec:
    return JobSpec(name="release", label="release", image=r.image, steps=r.steps, workdir=r.workdir,
                   timeout=r.timeout, memory=r.memory, cpus=r.cpus)


def _mounts(step: Step, ctx: JobCtx):
    extra = []
    for m in step.mounts:
        if m == "pins":
            extra += ["--mount", f"type=bind,src={ctx.pins_dir},dst=/ci/pins,readonly"]
        elif m == "python3_shim":
            extra += ["--mount", f"type=bind,src={DATA_SRC / 'python3.sh'},dst=/usr/bin/python3,readonly"]
    return tuple(extra)


def run_job(sb: Sandbox, spec: JobSpec, ctx: JobCtx, log):
    if spec.if_exists and not ctx.src.exists(ctx.sha, spec.if_exists):
        if ctx.base_ref and ctx.src.exists(ctx.base_ref, spec.if_exists):
            return "failure", f"required file missing: {spec.if_exists}"      # deleted by this change: not a skipped pass
        return "success", spec.if_exists_text
    if spec.pins_from:
        try:
            pins = parse_pins(ctx.src.blob(ctx.sha, spec.pins_from))
        except FileNotFoundError:
            pins = []
        except ValueError as e:
            return "failure", f"refused {spec.pins_from}: {e}"
        # The pins reach the container as a read-only file, never inside a command line.
        (ctx.pins_dir / "pins.txt").write_text("\n".join(pins) + "\n")
    cwd = "/ci/work" if spec.workdir == "." else f"/ci/work/{spec.workdir}"
    n = len(spec.steps)
    summaries, tests, side = [], "", None
    try:
        for i, step in enumerate(spec.steps, 1):
            label = f"{spec.label or spec.name} {i}/{n}"
            if step.network == "egress":
                side = sb.start_sidecar()
                sb.probe_blocked(side)
                net = f"container:{side}"
            else:
                net = "none"
                if side:
                    sb.stop_sidecar(side); side = None
            cmd = step.run
            for rx, repl in step.rewrites:
                cmd = re.sub(rx, repl, cmd)
            code, out = sb.run_step(spec.image, cwd, cmd, net, label, extra=_mounts(step, ctx),
                                    memory=spec.memory, cpus=spec.cpus, timeout=spec.timeout)
            tests = count_summary(out) or ""
            if "vitest" in step.run or "pytest" in step.run:
                if tests:
                    summaries.append(tests)
            if code != 0:
                return "failure", f"step {i}/{n} failed: {step.title or step.run} (exit {code}{', ' + tests if tests else ''})"
    finally:
        if side:
            sb.stop_sidecar(side)
    if spec.success_text:
        return "success", f"{spec.success_text} passed" + (f" ({tests})" if tests else "")
    joined = "; ".join(summaries)
    return "success", f"all {n} steps passed" + (f" ({joined})" if joined else "")
