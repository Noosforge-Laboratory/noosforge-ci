"""ONE small real-Docker smoke run (not part of the normal test run).

    flock /home/nhut-nguyen/.cache/tmp/noospire-heavy.lock python3 tests/smoke_docker.py [IMAGE]

Runs an `echo` job in an alpine container with --network none and a 256m limit, through the real Sandbox and job
runner, and checks that the container is gone afterwards. It refuses to run when less than 1200 MiB are available.
IMAGE defaults to the local `alpine` image id; nothing is pulled.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from noosforge_ci.config import Host                       # noqa: E402
from noosforge_ci.jobfile import JobSpec, Step             # noqa: E402
from noosforge_ci.runner import JobCtx, run_job            # noqa: E402
from noosforge_ci.sandbox import Sandbox, LABEL            # noqa: E402


def main():
    host = Host(memory="256m", cpus="1", tmpdir=os.environ.get("TMPDIR", "/home/nhut-nguyen/.cache/tmp"))
    avail = host.mem_avail_mb()
    if avail is None or avail < host.mem_need_mb:
        print(f"refusing: only {avail} MiB available (need {host.mem_need_mb})"); return 3
    image = sys.argv[1] if len(sys.argv) > 1 else subprocess.run(
        [*host.docker, "images", "alpine", "-q"], capture_output=True, text=True).stdout.split()[0]
    work = Path(tempfile.mkdtemp(prefix="nfci-smoke-", dir=host.tmpdir))
    lines = []
    sb = Sandbox(host, "smoke", lines.append)
    sb.work = work
    spec = JobSpec(name="smoke", label="smoke", image=image, steps=(Step(run="echo hello-from-noosforge-ci", network="none"),),
                   memory="256m", cpus="1", timeout=60)
    state, desc = run_job(sb, spec, JobCtx(None, "0" * 40, None), lines.append)
    left = subprocess.run([*host.docker, "ps", "-aq", "--filter", f"label={LABEL}"], capture_output=True, text=True).stdout.split()
    log = "\n".join(lines)
    ok = state == "success" and "hello-from-noosforge-ci" in log and "network: none" in log and not left
    print(f"image={image} state={state} desc={desc!r} leftover_containers={left}")
    print(log)
    work.rmdir()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
