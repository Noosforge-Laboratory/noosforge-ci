"""A job file kept on this machine (`job_file` in the config) for a repo that has none on its default branch."""
import unittest
from pathlib import Path

from noosforge_ci.config import ConfigError, Host, parse_config
from noosforge_ci.jobfile import read_host_jobfile
from tests.helpers import Base, DIGEST

ROOT = Path(__file__).resolve().parent.parent
HOST_JOBS = f'''
[job.host]
image = "{DIGEST}"
commands = ["echo from-host"]
'''


class HostJobFile(Base):
    jobfile = None

    def setUp(self):
        super().setUp()
        self.file = self.tmp / "private-folder" / "r.toml"
        self.file.parent.mkdir()
        self.file.write_text(HOST_JOBS)
        self.repo.job_file = self.file

    def test_used_when_the_repo_has_none(self):
        self.bot().run_once()
        self.assertEqual([(p["context"], p["state"]) for p in self.posts()],
                         [("noosforge-ci/host", "pending"), ("noosforge-ci/host", "success")])
        self.assertTrue(any("echo from-host" in " ".join(c) for c in self.docker_calls()))

    def test_repo_file_on_main_wins(self):
        self.advance_main({".noosforge-ci.toml": HOST_JOBS.replace("job.host", "job.repo")})
        self.bot().run_once()
        self.assertEqual({p["context"] for p in self.posts()}, {"noosforge-ci/repo"})

    def test_a_pr_cannot_bring_its_own_jobs(self):
        pr = self.pr_commit(5, {".noosforge-ci.toml": HOST_JOBS.replace("job.host", "job.evil"), "a.py": "x"})
        self.set_gh(main=self.main, prs=[(5, pr)])
        self.bot().run_once()
        self.assertEqual({p["context"] for p in self.posts()}, {"noosforge-ci/host"})

    def test_missing_or_bad_file_is_an_error_without_its_folder(self):
        for text in (None, "job = 1"):
            self.file.unlink() if text is None else self.file.write_text(text)
            self.rbot().check("main", full=True)
            last = self.posts()[-1]
            self.assertEqual((last["context"], last["state"]), ("noosforge-ci/config", "error"))
            self.assertNotIn("private-folder", last["description"])


class ShippedJobFiles(unittest.TestCase):
    def test_all_are_valid(self):
        files = sorted((ROOT / "config/jobs").glob("*.toml"))
        self.assertTrue(files)
        for f in files:
            self.assertTrue(read_host_jobfile(f, Host()).jobs, f.name)

    def test_config(self):
        repo = '[[repo]]\nname = "a/b"\n'
        self.assertEqual(parse_config(repo + 'job_file = "~/x.toml"').repos[0].job_file, Path.home() / "x.toml")
        self.assertIsNone(parse_config(repo).repos[0].job_file)
        for extra in ('job_file = "x.toml"', 'job_file = "/x.toml"\nprofile = "noospire"'):
            with self.assertRaises(ConfigError):
                parse_config(repo + extra)


if __name__ == "__main__":
    unittest.main()
