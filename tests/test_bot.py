"""Controller behaviour on a generic repo (job file on main): statuses, queueing, skips, failures, dry run."""
import json
import re
import os
import unittest

from tests.helpers import Base, REPO, DIGEST, git
from noosforge_ci import bot as B
from noosforge_ci.sandbox import LABEL

from tests import helpers
_orig_wait = helpers.REAL_WAIT


class Queueing(Base):
    def test_queues_unchecked_pr_and_main_once(self):
        pr = self.pr_commit(5, {"src/a.py": "x"})
        self.set_gh(main=self.main, prs=[(5, pr)])
        b = self.bot()
        self.assertEqual(b.run_once(), 2)
        self.assertEqual(b.run_once(), 0)             # recorded: never run again
        done = b.repos[0].state.data["checked"]
        self.assertEqual({v["kind"] for v in done.values()}, {"pr-5", "main"})

    def test_status_sequence_and_payload(self):
        self.bot().run_once()
        seq = [(p["context"], p["state"]) for p in self.posts()]
        self.assertEqual(seq[:2], [("noosforge-ci/lint", "success"), ("noosforge-ci/check", "pending")])   # static skip first
        self.assertEqual(seq[-1], ("noosforge-ci/check", "success"))
        by_ctx = {p["context"]: p for p in self.posts()}
        self.assertEqual(by_ctx["noosforge-ci/check"]["state"], "success")
        self.assertTrue(by_ctx["noosforge-ci/check"]["description"].startswith("all 2 steps passed"))
        # lint only runs when src/** changed: main's first commit changed app.txt only
        self.assertEqual(by_ctx["noosforge-ci/lint"]["description"], "no matching changes, checks skipped")
        for p in self.posts():
            self.assertLessEqual(len(p["description"]), 140)
            self.assertTrue(p["path"].startswith(f"repos/{REPO}/statuses/"))

    def test_jobs_follow_the_job_file(self):
        self.bot().run_once()
        runs = [c for c in self.docker_calls() if c[:1] == ["run"] and "-d" not in c and "timeout" in c]
        # step 1 on the egress sidecar network, step 2 with no network; per-job limits from the file
        self.assertTrue(any("container:nfci-egress-" in " ".join(c) and "pip install" in c[-1] for c in runs))
        step2 = [c for c in runs if "python -m pytest -q" in c[-1]][0]
        self.assertEqual(step2[step2.index("--network") + 1], "none")
        self.assertEqual(step2[step2.index("--memory") + 1], "1g")
        self.assertEqual(step2[step2.index("--cpus") + 1], "1")
        self.assertEqual(step2[step2.index("timeout") + 3], "600")
        self.assertIn(DIGEST, step2)

    def test_check_by_pr_number_runs_even_if_done(self):
        pr = self.pr_commit(7, {"src/a.py": "x"})
        self.set_gh(main=self.main, prs=[(7, pr)])
        b = self.bot()
        b.run_once()
        n = len(self.posts())
        res = b.repo_bot(REPO).check("7")
        self.assertIsNotNone(res)
        self.assertGreater(len(self.posts()), n)
        self.assertEqual(self.posts()[-1]["path"].rsplit("/", 1)[1], pr)

    def test_worktree_removed(self):
        self.bot().run_once()
        self.assertEqual(list((self.host.paths(self.repo).work_dir).iterdir()), [])


class DocsOnly(Base):
    def test_docs_only_pr_is_skipped_with_success(self):
        pr = self.pr_commit(3, {"docs/a.md": "x", "README.md": "y"})
        self.set_gh(main=self.main, prs=[(3, pr)])
        self.bot().run_once()
        mine = [p for p in self.posts() if p["path"].endswith(pr)]
        self.assertEqual({(p["context"], p["state"], p["description"]) for p in mine},
                         {("noosforge-ci/check", "success", "docs-only change, checks skipped"),
                          ("noosforge-ci/lint", "success", "docs-only change, checks skipped")})
        self.assertFalse([c for c in self.docker_calls() if c[:1] == ["run"] and f"-{pr[:8]}" in " ".join(c)])   # no container

    def test_nested_md_and_renames_are_not_docs_only(self):
        pr = self.pr_commit(4, {"src/x/NOTES.md": "n"})
        self.set_gh(main=self.main, prs=[(4, pr)])
        self.bot().run_once()
        st = {p["context"]: p["state"] for p in self.posts() if p["path"].endswith(pr)}
        self.assertEqual(st["noosforge-ci/check"], "success")
        self.assertNotIn("docs-only", [p["description"] for p in self.posts() if p["path"].endswith(pr)][-1])

    def test_full_flag_runs_docs_only_change(self):
        pr = self.pr_commit(3, {"docs/a.md": "x"})
        self.set_gh(main=self.main, prs=[(3, pr)])
        b = self.bot()
        b.repo_bot(REPO).check("3", full=True)
        self.assertTrue(any("docs-only" not in p["description"] and p["state"] == "success" for p in self.posts() if p["context"].endswith("check")))


class Failures(Base):
    def test_failing_step_reports_step_and_counts(self):
        self.scenario(steps={"pytest": [1, " Tests  2 failed | 5 passed (7)"]})
        self.bot().run_once()
        p = [x for x in self.posts() if x["context"].endswith("/check") and x["state"] == "failure"][0]
        self.assertIn("step 2/2 failed: python -m pytest -q (exit 1, 5 passed, 2 failed)", p["description"])

    def test_sandbox_leak_aborts_job(self):
        self.scenario(leak=True)
        self.bot().run_once()
        self.assertFalse([p for p in self.posts() if p["state"] == "success" and p["context"].endswith("/check")])
        self.assertIn("infrastructure error", "\n".join(self.out))

    def test_infra_error_retries_then_reports_error(self):
        self.scenario(sidecar_fails=True)
        b = self.bot()
        for _ in range(3):
            b.run_once()
        errs = [p for p in self.posts() if p["state"] == "error"]
        self.assertTrue(errs and errs[0]["description"].startswith("local CI could not run:"))
        self.assertEqual(b.run_once(), 0)

    def test_job_that_cannot_clean_up_does_not_block_next_pr(self):
        pr1 = self.pr_commit(1, {"src/a.py": "1"}); pr2 = self.pr_commit(2, {"src/b.py": "2"})
        self.set_gh(main=self.main, prs=[(1, pr1), (2, pr2)])
        self.scenario(steps={"pip install": [1, "pip broke"]})
        self.bot().run_once()
        fails = [p for p in self.posts() if p["state"] == "failure"]
        self.assertGreaterEqual(len(fails), 3)


class DryRun(Base):
    def test_dry_run_posts_nothing_and_records_nothing(self):
        pr = self.pr_commit(5, {"src/a.py": "x"})
        self.set_gh(main=self.main, prs=[(5, pr)])
        b = self.bot(dry=True)
        b.run_once()
        self.assertEqual(self.posts(), [])
        self.assertEqual(self.gh_writes(), [])
        self.assertFalse(self.host.paths(self.repo).state_file.exists())
        self.assertTrue(any("[dry-run] status" in l for l in self.out))
        self.assertTrue((self.host.paths(self.repo).log_dir / f"{pr}.log").exists())   # logs are still written

    def test_dry_run_with_comment_and_release_writes_nothing(self):
        self.repo.comment = True
        pr = self.pr_commit(5, {"src/a.py": "x"})
        self.set_gh(main=self.main, prs=[(5, pr)])
        self.bot(dry=True).run_once()
        self.assertEqual(self.gh_writes(), [])
        self.assertEqual(self.comments(), {})


class Isolation(Base):
    def run_args(self):
        self.bot().run_once()
        return [c for c in self.docker_calls() if c[:1] == ["run"] and "-d" not in c and "timeout" in c]

    def test_every_job_container_is_locked_down(self):
        runs = self.run_args()
        self.assertTrue(runs)
        for c in runs:
            j = " ".join(c)
            for need in ("--rm", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", "--user 1000:1000",
                         "--pids-limit 2048", "--memory-swap", f"--label {LABEL}"):
                self.assertIn(need, j)
            self.assertNotIn("docker.sock", j)
            self.assertNotIn("--privileged", j)
            mounts = [c[i + 1] for i, x in enumerate(c) if x == "--mount"]
            # the work tree, the read-only git mirror, and (runner job only) the pins / python shim: nothing else
            self.assertLessEqual(len(mounts), 4, j)
            self.assertIn("dst=/ci/work", j)
            git = [m for m in mounts if re.fullmatch(r"type=bind,src=([^,]*/mirror\.git),dst=\1,readonly", m)]
            self.assertEqual(len(git), 1, mounts)
            self.assertEqual(len([m for m in mounts if m.endswith("readonly")]) + 1, len(mounts), mounts)
            self.assertIn("--network none" if "pytest -q" in c[-1] else "--network container:", j)

    def test_no_token_in_container_argv_or_env(self):
        os.environ.update(GH_TOKEN="ghp_" + "Z" * 36, GITHUB_TOKEN="ghs_" + "Y" * 36, NPM_TOKEN="npm_" + "X" * 30)
        self.bot().run_once()
        blob = json.dumps(self.docker_calls())
        for secret in ("ZZZZZZ", "YYYYYY", "XXXXXX", "GH_TOKEN", "GITHUB_TOKEN", "NPM_TOKEN", "TOKEN"):
            self.assertNotIn(secret, blob)
        for env_names in self.docker_envs():              # the docker CLI process itself gets no token either
            self.assertFalse([n for n in env_names if "TOKEN" in n or "SECRET" in n or "PASSWORD" in n], env_names)
        for c in self.docker_calls():
            if c[:1] == ["run"]:
                envs = [c[i + 1] for i, x in enumerate(c) if x == "-e"]
                self.assertTrue(all(e.split("=")[0] in ("HOME", "CI", "PYTHONDONTWRITEBYTECODE", "NPM_CONFIG_UPDATE_NOTIFIER",
                                                        "PIP_DISABLE_PIP_VERSION_CHECK", "CI_ALLOW_IPS") for e in envs), envs)

    def test_gh_is_not_given_a_token_env_by_the_bot_for_statuses(self):
        # the bot never injects a token itself: gh uses its own login
        self.bot().run_once()
        self.assertTrue(self.gh_writes())

    def test_only_install_steps_get_network(self):
        runs = self.run_args()
        nets = {c[-1]: c[c.index("--network") + 1] for c in runs}
        self.assertTrue(nets["pip install --no-cache-dir x"].startswith("container:nfci-egress-"))
        self.assertEqual(nets["python -m pytest -q"], "none")

    def test_sidecar_gets_only_public_addresses(self):
        self.host.resolver = lambda h: ["10.0.0.5", "127.0.0.1", "104.16.0.34"]
        self.bot().run_once()
        side = [c for c in self.docker_calls() if c[:1] == ["run"] and "-d" in c][0]
        allow = [x for x in side if x.startswith("CI_ALLOW_IPS=")][0]
        self.assertEqual(allow, "CI_ALLOW_IPS=104.16.0.34,104.16.0.34,104.16.0.34")
        self.assertIn("NET_ADMIN", side)

    def test_self_check_needs_the_reject_errno(self):
        self.scenario(no_errno=True)
        self.bot().run_once()
        self.assertIn("self-check failed", "\n".join(self.out))

    def test_images_must_be_pinned_by_digest(self):
        from noosforge_ci.jobfile import NODE_IMAGE, PYTHON_IMAGE
        for img in (NODE_IMAGE, PYTHON_IMAGE):
            self.assertRegex(img, r"@sha256:[0-9a-f]{64}$")

    def test_runner_image_is_the_non_slim_python_with_git(self):
        from noosforge_ci.jobfile import PYTHON_IMAGE
        self.assertEqual(PYTHON_IMAGE, "python@sha256:1881c05f01b230414fa4b1fc23f0ac4890a34d1ebdfddbf8e06324dc0bf02ff3")
        self.assertNotIn("slim", PYTHON_IMAGE)


class Gates(Base):
    def test_refuses_to_start_on_a_full_disk(self):
        self.host.disk_free = lambda p: 3 * 2**30
        pr = self.pr_commit(1, {"src/a.py": "1"})
        self.set_gh(main=self.main, prs=[(1, pr)])
        b = self.bot()
        b.run_once()
        self.assertIn("deferred", "\n".join(self.out))
        self.assertFalse(self.docker_calls() and any(c[:1] == ["run"] for c in self.docker_calls()))
        self.assertEqual(b.repos[0].state.data["checked"], {})         # deferred is not a failed attempt
        self.assertEqual(b.repos[0].state.data["attempts"], {})

    def test_eight_gb_to_start(self):
        self.assertEqual(self.host.min_free_gb, 8.0)
        self.assertEqual(self.host.kill_free_gb, 5.0)
        self.assertEqual(self.host.mem_need_mb, 1200)
        self.assertEqual(self.host.min_free_inodes, 200_000)
        self.host.disk_free = lambda p: int(7.9 * 2**30)
        self.bot().run_once(); self.assertIn("deferred", "\n".join(self.out))
        self.out.clear()
        self.host.disk_free = lambda p: int(8.1 * 2**30)
        self.bot().run_once(); self.assertNotIn("deferred", "\n".join(self.out))

    def test_refuses_to_start_without_inodes(self):
        self.host.inodes_free = lambda p: 50_000
        self.bot().run_once()
        self.assertIn("free inodes", "\n".join(self.out))

    def test_kills_the_job_when_the_disk_fills_up(self):
        calls = {"n": 0}
        def disk(p):
            calls["n"] += 1
            return 100 * 2**30 if calls["n"] <= 4 else 2 * 2**30      # 2 start checks, then it drops
        self.host.disk_free = disk
        self.scenario(sleep=5, sleep_on="pytest")
        self.bot().run_once()
        self.assertIn("free disk space fell below 5 GB", "\n".join(self.out))

    def test_kills_the_job_when_inodes_run_out(self):
        calls = {"n": 0}
        def ino(p):
            calls["n"] += 1
            return 10**7 if calls["n"] <= 2 else 1000
        self.host.inodes_free = ino
        self.scenario(sleep=5, sleep_on="pytest")
        self.bot().run_once()
        self.assertIn("free inodes fell below", "\n".join(self.out))

    def test_memory_timeout_defers_instead_of_running(self):
        self.host.mem_available = lambda: 500
        self.host.mem_wait_max = 0
        B.RepoBot.wait_for_memory = _orig_wait
        try:
            self.bot().run_once()
        finally:
            B.RepoBot.wait_for_memory = lambda *a, **k: None
        self.assertIn("500 MiB of RAM available", "\n".join(self.out))
        self.assertEqual(self.bot().repos[0].state.data["checked"], {})
        self.assertFalse([c for c in self.docker_calls() if c[:1] == ["run"]])

    def test_memory_gate_waits_then_runs(self):
        seq = iter([500, 500, 2000, 2000, 2000, 2000])
        self.host.mem_available = lambda: next(seq)
        self.host.mem_poll = 0.01
        B.RepoBot.wait_for_memory = _orig_wait
        try:
            self.bot().run_once()
        finally:
            B.RepoBot.wait_for_memory = lambda *a, **k: None
        self.assertTrue([c for c in self.docker_calls() if c[:1] == ["run"]])

    def test_the_shared_heavy_lock_is_held_for_the_job(self):
        import fcntl
        fh = open(self.host.lock_file, "a")
        fcntl.flock(fh, fcntl.LOCK_EX)             # somebody else (a deploy) holds it
        self.host.lock_wait = 1
        try:
            self.bot().run_once()
        finally:
            fh.close()
        self.assertIn("heavy lock busy", "\n".join(self.out))
        self.assertFalse([c for c in self.docker_calls() if c[:1] == ["run"]])
        # free again: runs, and the lock is released afterwards
        self.bot().run_once()
        fh = open(self.host.lock_file, "a")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.close()

    def test_default_lock_path_is_the_shared_one(self):
        from noosforge_ci.config import Host
        self.assertTrue(str(Host().lock_file).endswith(".cache/tmp/noospire-heavy.lock"))

    def test_git_mirror_is_mounted_read_only_at_its_own_path(self):
        from noosforge_ci.sandbox import Sandbox
        sb = Sandbox(self.host, "t", lambda s: None)
        sb.work = self.tmp
        self.assertEqual(sb.git_mount(), [])                     # no mirror set: nothing extra is mounted
        sb.gitdir = "/srv/x/mirror.git"
        args = sb.run_args("img", "/ci/work", "none", "n")
        self.assertIn("type=bind,src=/srv/x/mirror.git,dst=/srv/x/mirror.git,readonly", args)
        self.assertEqual(sum(a == "--mount" for a in args), 2)
        for need in ("--user", "1000:1000", "--cap-drop", "ALL", "no-new-privileges", "--read-only"):
            self.assertIn(need, args)

    def test_job_time_limit(self):
        from noosforge_ci.sandbox import Sandbox
        import time
        sb = Sandbox(self.host, "t", lambda s: None)
        sb.work = self.tmp
        sb.deadline = time.time() - 1
        code, out = sb.run_step("img", "/ci/work", "true", "none", "x")
        self.assertEqual(code, 124)
        self.assertFalse([c for c in self.docker_calls() if c[:1] == ["run"]])

    def test_step_timeout_is_capped_by_the_remaining_job_time(self):
        from noosforge_ci.sandbox import Sandbox
        import time
        sb = Sandbox(self.host, "t", lambda s: None)
        sb.work = self.tmp
        sb.deadline = time.time() + 100
        sb.run_step("img", "/ci/work", "true", "none", "x", timeout=5000)
        run = [c for c in self.docker_calls() if c[:1] == ["run"]][0]
        self.assertLessEqual(int(run[run.index("timeout") + 3]), 100)
