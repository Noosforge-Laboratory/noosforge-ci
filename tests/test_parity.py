"""The built-in `noospire` profile must behave exactly like the old noospire tools/local-ci bot (commit c92259f).

tests/fixtures/legacy_local_ci.py is a verbatim copy of that bot. Both bots are run side by side against the same
fake gh, the same git origin and the same stub docker; the Docker calls (after normalising names that are meant to
differ, such as the container label) and the posted statuses must be identical.
"""
import importlib.util
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

from tests.helpers import Base, FAKE_GH, FAKE_DOCKER, FIXTURES, REPO, git
from noosforge_ci import bot as B
from noosforge_ci.config import Host, RepoCfg
from noosforge_ci.profiles import DASH_STEPS, RUNNER_INSTALL, RUNNER_TEST, noospire
from noosforge_ci.jobfile import NODE_IMAGE, PYTHON_IMAGE, skip_by_paths

spec = importlib.util.spec_from_file_location("legacy_local_ci", FIXTURES / "legacy_local_ci.py")
L = importlib.util.module_from_spec(spec)
sys.modules["legacy_local_ci"] = L
spec.loader.exec_module(L)
L.Bot.wait_for_memory = lambda *a, **k: None

NOTE = lambda s: re.sub(r" in \d+s", " in Ns", s)


def normalise(argv):
    out = []
    for a in argv:
        a = re.sub(r"\b(nfci|ci)-(job|egress)-[0-9a-f]{8}(-\d+)?", lambda m: m.group(2).upper() + (m.group(3) or ""), a)
        a = a.replace("noospire-local-ci=1", "LABEL").replace("noosforge-ci=1", "LABEL")
        a = re.sub(r"src=[^,]*\bwork/[0-9a-f]{40},dst=/ci/work", "src=WORK,dst=/ci/work", a)
        a = re.sub(r"src=[^,]*,dst=/ci/pins", "src=PINS,dst=/ci/pins", a)
        a = re.sub(r"src=[^,]*,dst=/egress.sh", "src=EGRESS,dst=/egress.sh", a)
        a = re.sub(r"src=[^,]*python3.sh,dst=/usr/bin/python3", "src=PY3,dst=/usr/bin/python3", a)
        out.append(a)
    return out


class Parity(Base):
    profile = "noospire"
    prefix = "local-ci"
    jobfile = None

    def seed(self):
        (self.origin / ".github/workflows").mkdir(parents=True)
        shutil.copy(FIXTURES / "noospire-ci.yml", self.origin / ".github/workflows/ci.yml")
        (self.origin / "runner").mkdir(); (self.origin / "runner/requirements.txt").write_text("httpx==1\n")
        (self.origin / "backend").mkdir(); (self.origin / "backend/requirements-dev.txt").write_text("-r requirements.txt\npytest==9.2.0\n")

    def legacy_cfg(self, tag):
        d = self.tmp / f"legacy-{tag}"; d.mkdir()
        fake = d / "fake"; fake.mkdir()
        for name, body in (("gh", FAKE_GH), ("docker", FAKE_DOCKER)):
            p = fake / name; p.write_text(body); p.chmod(p.stat().st_mode | stat.S_IEXEC)
        for f in ("main", "prs.jsonl", "pr_heads.json", "perms.json"):
            shutil.copy(self.d / f, fake / f)
        if (self.d / "scenario.json").exists():
            shutil.copy(self.d / "scenario.json", fake / "scenario.json")
        cfg = L.Config(repo=REPO, gh=[str(fake / "gh")], docker=[str(fake / "docker"), "--context", "default"],
                       fetch_url=str(self.origin), data_dir=d / "data", cache_dir=d / "cache", lock_file=d / "heavy.lock",
                       tmpdir=str(self.tmp), lock_wait=5, resolver=lambda h: ["104.16.0.34", "151.101.0.223"],
                       disk_free=lambda p: 100 * 2**30, inodes_free=lambda p: 10**7, mem_available=lambda: 4000, sample_interval=0.2,
                       egress_script=FIXTURES / "egress.sh")
        return cfg, fake

    def run_both(self, **kw):
        """Runs main and every open PR on both bots; returns (legacy, new) as (docker calls, statuses)."""
        cfg, fake = self.legacy_cfg("a")
        old_out = []
        lb = L.Bot(cfg, out=old_out.append)
        lb.run_once()
        old_docker = [normalise(json.loads(l)["argv"]) for l in (fake / "docker.jsonl").read_text().splitlines()] if (fake / "docker.jsonl").exists() else []
        old_posts = [json.loads(l) for l in (fake / "posts.jsonl").read_text().splitlines()] if (fake / "posts.jsonl").exists() else []
        # the new bot: same inputs
        self.bot().run_once()
        new_docker = [normalise(a) for a in self.docker_calls()]
        new_posts = self.posts()
        return old_docker, old_posts, new_docker, new_posts

    def assert_same(self, od, op, nd, np):
        self.assertTrue(od, "the legacy bot made no docker calls: the scenario tests nothing")
        # Docker: skip the ps/rm housekeeping of startup, compare every call in order
        self.assertEqual(od, nd)
        f = lambda posts: [(p["path"], p["context"], p["state"], NOTE(p["description"])) for p in posts]
        self.assertEqual(f(op), f(np))

    def test_main_commit_runs_identical_jobs(self):
        self.assert_same(*self.run_both())

    def test_pr_with_notes_and_sensitive_files(self):
        pr = self.pr_commit(9, {"apps/dash/package.json": "{}", "runner/requirements.txt": "httpx==2\n", "tools/local-ci/x.py": "1"})
        self.set_gh(main=self.main, prs=[(9, pr)])
        od, op, nd, np = self.run_both()
        self.assert_same(od, op, nd, np)
        self.assertTrue(any("PR edits" in p["description"] for p in np))

    def test_failing_steps_report_identically(self):
        self.scenario(steps={"vitest run --config": [1, " Tests  2 failed | 5 passed (7)"], "pytest": [1, "3 failed, 9 passed in 1.00s"]})
        self.assert_same(*self.run_both())

    def test_docs_only_pr(self):
        pr = self.pr_commit(2, {"docs/x.md": "d", "README.md": "r"})
        self.set_gh(main=self.main, prs=[(2, pr)])
        self.assert_same(*self.run_both())

    def test_pr_without_runner_dir_and_bad_pins(self):
        pr = self.pr_commit(3, {"backend/requirements-dev.txt": "pytest==9; rm -rf /\n"})
        self.set_gh(main=self.main, prs=[(3, pr)])
        od, op, nd, np = self.run_both()
        self.assert_same(od, op, nd, np)
        self.assertTrue(any("refused backend/requirements-dev.txt" in p["description"] for p in np))

    def test_infra_error_sidecar(self):
        self.scenario(sidecar_fails=True)
        od, op, nd, np = self.run_both()
        self.assertEqual(op, np)

    def test_contexts_images_commands_and_limits(self):
        js = noospire()
        self.assertEqual([j.name for j in js.jobs], ["dash", "runner"])
        self.assertEqual(L.CONTEXTS, ("local-ci/dash", "local-ci/runner"))
        self.assertEqual([f"{self.prefix}/{j.name}" for j in js.jobs], list(L.CONTEXTS))
        self.assertEqual(js.jobs[0].image, L.NODE_IMAGE); self.assertEqual(NODE_IMAGE, L.NODE_IMAGE)
        self.assertEqual(js.jobs[1].image, L.PYTHON_IMAGE); self.assertEqual(PYTHON_IMAGE, L.PYTHON_IMAGE)
        from noosforge_ci.config import EGRESS_IMAGE, REGISTRY_HOSTS, STEP_TIMEOUT, JOB_TIMEOUT
        self.assertEqual(EGRESS_IMAGE, L.EGRESS_IMAGE)
        self.assertEqual(REGISTRY_HOSTS, L.REGISTRY_HOSTS)
        self.assertEqual(STEP_TIMEOUT, L.STEP_TIMEOUT)
        self.assertEqual(JOB_TIMEOUT, L.Config.job_timeout)
        h, c = Host(), L.Config()
        for attr in ("memory", "cpus", "pids", "min_free_gb", "kill_free_gb", "min_free_inodes", "kill_free_inodes",
                     "mem_need_mb", "mem_wait_max", "mem_poll", "bridge_probe", "sample_interval", "lock_wait", "log_days", "interval"):
            self.assertEqual(getattr(h, attr), getattr(c, attr), attr)
        self.assertEqual(h.lock_file, c.lock_file)

    def test_steps_match_the_ci_yml_on_main(self):
        _, steps = L.parse_ci_steps((FIXTURES / "noospire-ci.yml").read_text())
        self.assertEqual(list(DASH_STEPS), steps)
        self.assertEqual(list(DASH_STEPS), [s.run for s in noospire().jobs[0].steps])
        self.assertEqual(noospire().jobs[0].workdir, L.parse_ci_steps((FIXTURES / "noospire-ci.yml").read_text())[0])

    def test_docs_rule_equals_the_old_rule(self):
        files = [["docs/a.md"], ["README.md", "docs/x/y.png"], ["a/b.md"], ["runner/lab/x.md"], ["docs/a", "src/x"], ["NOTES.md", "x.py"],
                 [], ["docs"], ["docsx/a.md"], ["a.mdx"], ["docs/"]]
        for fs in files:
            self.assertEqual(skip_by_paths(fs, noospire().paths_ignore), L.is_docs_only(fs), fs)

    def test_runner_commands_are_the_old_ones(self):
        r = noospire().jobs[1]
        self.assertEqual(r.steps[0].run, RUNNER_INSTALL)
        self.assertEqual(r.steps[1].run, RUNNER_TEST)
        src = (FIXTURES / "legacy_local_ci.py").read_text()
        self.assertIn(RUNNER_INSTALL, src)
        self.assertIn(RUNNER_TEST, src)

    def test_change_notes_equal_the_old_ones(self):
        from noosforge_ci.jobfile import change_note
        cases = [["apps/dash/package.json"], [".github/workflows/ci.yml"], ["tools/local-ci/local_ci.py", "tsconfig.base.json", "a/vitest.config.ts"],
                 ["runner/requirements-dev.txt", "package-lock.json", "apps/dash/package.json", "tsconfig.json", "x/tsconfig.build.json"], ["src/a.py"]]
        for kind in ("main", "pr-4"):
            for fs in cases:
                self.assertEqual(change_note(fs, kind, noospire().notes), L.change_note(fs, kind), (kind, fs))


if __name__ == "__main__":
    unittest.main()
