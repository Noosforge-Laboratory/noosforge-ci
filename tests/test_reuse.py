"""A pass is used again for another commit with exactly the same files, and only then."""
import json
import unittest
from unittest import mock

from tests.helpers import Base, DIGEST, JOBFILE, REPO
from noosforge_ci import bot as B
from noosforge_ci.config import ConfigError, parse_config


class Merged(Base):
    files = {"src/a.py": "x"}

    def checked_pr(self, files=None):
        pr = self.pr_commit(5, files or self.files)
        self.set_gh(main=self.main, prs=[(5, pr)])
        self.bot().run_once()
        return pr

    def merge(self, files=None):
        """Main gets the files of the PR (another commit with the same tree), and the bot has its next turn."""
        self.set_gh(main=self.main, prs=[])
        sha = self.advance_main(files or self.files)
        self.before = len(self.jobs())
        self.bot().run_once()
        return sha

    def jobs(self):
        return [c for c in self.docker_calls() if c[:1] == ["run"] and "-d" not in c and "timeout" in c]

    def ran(self):
        return len(self.jobs()) - self.before

    def last(self, sha, job="check"):
        return [p for p in self.posts() if p["path"].endswith(sha) and p["context"].endswith("/" + job)][-1]


class Reuse(Merged):
    def test_main_after_a_merge_is_not_checked_twice(self):
        pr = self.checked_pr()
        sha = self.merge()
        self.assertNotEqual(pr, sha)
        self.assertEqual(self.ran(), 0)
        for job in ("check", "lint"):
            p = self.last(sha, job)
            self.assertEqual(p["state"], "success")
            self.assertIn(f"same files as {pr[:8]}, checked less than 1min ago: all ", p["description"])
            self.assertLessEqual(len(p["description"]), 140)
        self.assertEqual(self.bot().run_once(), 0)          # recorded like any other result
        self.assertEqual(B.State(self.host.paths(self.repo).state_file).data["last_main"], sha)

    def test_the_log_says_where_the_result_comes_from(self):
        pr = self.checked_pr()
        sha = self.merge()
        self.assertIn(f"check: not run, same files as {pr[:8]}", (self.host.paths(self.repo).log_dir / f"{sha}.log").read_text())

    def test_other_files_are_checked(self):
        self.checked_pr()
        self.merge({"src/a.py": "y"})
        self.assertGreater(self.ran(), 0)

    def test_a_failure_is_never_used_again(self):
        self.scenario(steps={"pytest": [1, " Tests  2 failed | 5 passed (7)"]})
        self.checked_pr()
        self.scenario()
        sha = self.merge()
        self.assertGreater(self.ran(), 0)
        self.assertTrue(self.last(sha)["description"].startswith("all 2 steps passed"))
        self.assertIn("same files", self.last(sha, "lint")["description"])       # the other job had passed

    def test_other_limits_check_again(self):
        self.checked_pr()
        self.host.memory = "3g"
        self.merge()
        self.assertGreater(self.ran(), 0)

    def test_another_version_of_the_bot_checks_again(self):
        self.checked_pr()
        with mock.patch.object(B, "code_id", lambda: "another version"):
            self.merge()
        self.assertGreater(self.ran(), 0)

    def test_an_old_pass_does_not_count(self):
        self.checked_pr()
        later = B.time.time() + 24 * 3600 + 60
        with mock.patch.object(B.time, "time", lambda: later):
            self.merge()
        self.assertGreater(self.ran(), 0)

    def test_a_pass_from_the_future_does_not_count(self):       # this laptop's clock has jumped before
        self.checked_pr()
        earlier = B.time.time() - 3600
        with mock.patch.object(B.time, "time", lambda: earlier):
            self.merge()
        self.assertGreater(self.ran(), 0)

    def test_it_can_be_turned_off(self):
        self.repo.reuse_hours = 0
        self.checked_pr()
        self.merge()
        self.assertGreater(self.ran(), 0)
        self.assertEqual(B.State(self.host.paths(self.repo).state_file).data["passed"], {})

    def test_a_check_asked_for_by_hand_always_runs(self):
        self.checked_pr()
        self.merge()
        self.before = len(self.jobs())
        self.bot().repo_bot(REPO).check("main")
        self.assertGreater(self.ran(), 0)

    def test_a_dry_run_leaves_nothing_to_use_again(self):
        pr = self.pr_commit(5, self.files)
        self.set_gh(main=self.main, prs=[(5, pr)])
        self.bot(dry=True).run_once()
        self.merge()
        self.assertGreater(self.ran(), 0)

    def test_old_entries_are_removed(self):
        self.checked_pr()
        st = B.State(self.host.paths(self.repo).state_file)
        with st.txn():
            for v in st.data["passed"].values():
                v["t"] -= 25 * 3600
            old = set(st.data["passed"])
        self.advance_main({"src/b.py": "z"})
        self.bot().run_once()
        st.load()
        self.assertTrue(st.data["passed"])
        self.assertFalse(old & set(st.data["passed"]))


class HostJobFile(Merged):
    """The job file is not among the files of the commit: an edit of it has to count too."""
    jobfile = None

    def setUp(self):
        super().setUp()
        self.repo.job_file = self.tmp / "job.toml"
        self.repo.job_file.write_text(JOBFILE)

    def test_another_command_is_checked(self):
        self.checked_pr()
        self.repo.job_file.write_text(JOBFILE.replace("python -m pytest -q", "python -m pytest -q --strict-markers"))
        sha = self.merge()
        self.assertGreater(self.ran(), 0)
        self.assertIn("same files", self.last(sha, "lint")["description"])       # this job is as before


class Release(Merged):
    jobfile = JOBFILE + f'''
[release]
image = "{DIGEST}"
commands = ["echo build"]
[release.parts]
app = ["src/**"]
'''

    def test_the_release_plan_is_about_the_commit_and_is_always_built(self):
        self.checked_pr()
        sha = self.merge()
        new = self.jobs()[self.before:]
        self.assertTrue([c for c in new if "echo build" in c[-1]])
        self.assertFalse([c for c in new if "pytest" in c[-1] or "ruff" in c[-1]])
        self.assertIn("same files", self.last(sha)["description"])
        self.assertNotIn("same files", self.last(sha, "release")["description"])


class Config(unittest.TestCase):
    def parse(self, line):
        return parse_config(f'[[repo]]\nname = "o/r"\n{line}\n').repos[0].reuse_hours

    def test_reuse_hours(self):
        self.assertEqual(self.parse(""), 24)
        self.assertEqual(self.parse("reuse_hours = 0"), 0)
        for bad in ("reuse_hours = -1", "reuse_hours = 169", 'reuse_hours = "24"'):
            with self.assertRaises(ConfigError):
                self.parse(bad)
