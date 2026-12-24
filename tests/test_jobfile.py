import unittest

from noosforge_ci.config import ConfigError, Host
from noosforge_ci.jobfile import (parse_jobfile, glob_re, skip_by_paths, job_selected, change_note, NoteRules, JOBFILE)
from tests.helpers import DIGEST, JOBFILE as GOOD

H = Host()


def parse(text, host=H):
    return parse_jobfile(text, host)


class JobFile(unittest.TestCase):
    def bad(self, text, frag, host=H):
        with self.assertRaises(ConfigError) as cm:
            parse(text, host)
        self.assertIn(frag, str(cm.exception))

    def test_good_file(self):
        js = parse(GOOD)
        self.assertEqual([j.name for j in js.jobs], ["check", "lint"])
        c = js.jobs[0]
        self.assertEqual((c.image, c.timeout, c.memory, c.cpus), (DIGEST, 600, "1g", "1"))
        self.assertEqual([(s.run, s.network) for s in c.steps], [("pip install --no-cache-dir x", "egress"), ("python -m pytest -q", "none")])
        self.assertEqual(js.jobs[1].paths, ("src/**",))
        self.assertEqual(js.paths_ignore, ("docs/**", "*.md"))

    def test_the_bots_own_job_file_is_valid(self):
        from pathlib import Path
        text = (Path(__file__).resolve().parent.parent / JOBFILE).read_text()
        js = parse(text)
        self.assertTrue(js.jobs)

    def test_unknown_keys_refused(self):
        self.bad("secrets = 1\n[job.a]\nimage='x'\ncommands=['y']", "unknown key")
        self.bad(f'[job.a]\nimage="{DIGEST}"\ncommands=["y"]\nenv = {{ A = "b" }}', "unknown key")
        self.bad(f'[job.a]\nimage="{DIGEST}"\ncommands=[{{run="y", sudo=true}}]', "unknown key")
        self.bad(f'[release]\nimage="{DIGEST}"\ncommands=["y"]\ndeploy_command="x"\nparts={{a=["x"]}}', "unknown key")

    def test_required_and_malformed(self):
        self.bad("", "defines no")
        self.bad(f'[job.a]\nimage="{DIGEST}"', "commands")
        self.bad(f'[job.a]\nimage="{DIGEST}"\ncommands=[]', "non-empty")
        self.bad(f'[job.a]\ncommands=["x"]', "image")
        self.bad(f'[job.A]\nimage="{DIGEST}"\ncommands=["x"]', "job names")
        self.bad(f'[job.release]\nimage="{DIGEST}"\ncommands=["x"]', "reserved")
        self.bad(f'[job.a]\nimage="{DIGEST}"\ncommands=["x"]\nnetwork="host"', "network")
        self.bad(f'[job.a]\nimage="{DIGEST}"\ncommands=[{{run="x", network="bridge"}}]', "network")
        self.bad(f'[job.a]\nimage="{DIGEST}"\ncommands=[""]', "empty")
        self.bad(f'[job.a]\nimage="{DIGEST}"\ncommands=["x"]\nworkdir="/etc"', "workdir")
        self.bad(f'[job.a]\nimage="{DIGEST}"\ncommands=["x"]\nworkdir="../x"', "workdir")
        self.bad(f'[job.a]\nimage="{DIGEST}"\ncommands=["x"]\npaths=["/abs"]', "relative")
        self.bad("version = 2\n" + GOOD, "version")
        self.bad("job = [", "not valid TOML")

    def test_images_must_be_pinned_unless_the_host_allows_it(self):
        self.bad('[job.a]\nimage="alpine:3.20"\ncommands=["x"]', "pinned by digest")
        h = Host(allow_unpinned_images=True)
        self.assertEqual(parse('[job.a]\nimage="alpine:3.20"\ncommands=["x"]', h).jobs[0].image, "alpine:3.20")
        self.bad('[job.a]\nimage="Bad Image!"\ncommands=["x"]', "malformed", h)

    def test_a_job_cannot_exceed_the_host_limits(self):
        base = f'[job.a]\nimage="{DIGEST}"\ncommands=["x"]\n'
        self.bad(base + "timeout = 99999", "exceeds the host limit")
        self.bad(base + 'memory = "64g"', "exceeds the host limit")
        self.bad(base + 'cpus = "16"', "cpus")
        self.bad(base + "timeout = 5", ">=")
        parse(base + 'timeout = 2700\nmemory="2560m"\ncpus="2"')

    def test_release_table(self):
        ok = f'[release]\nimage="{DIGEST}"\ncommands=["npm run build"]\nmigrations_glob="db/migrations/*.sql"\nartifacts=["dist/**"]\n[release.parts]\nweb=["web/**"]\nmigrations=["db/migrations/**"]'
        js = parse(ok)
        self.assertEqual(sorted(js.release.parts), ["migrations", "web"])
        self.bad(ok.replace("[release.parts]\nweb=[\"web/**\"]\nmigrations=[\"db/migrations/**\"]", ""), "parts")
        self.bad(ok.replace("npm run build", "wrangler deploy"), "deploy step")
        self.bad(ok.replace("npm run build", "docker push x"), "deploy step")
        self.bad(ok.replace("npm run build", "git push origin main"), "deploy step")
        self.bad(ok.replace('web=', 'Web='), "part name")

    def test_job_file_comes_only_from_the_default_branch(self):
        # the reader is bot.jobset(): it reads refs/ci/base. Covered end to end in test_trust (PR cannot change checks).
        pass


class Globs(unittest.TestCase):
    def test_glob_rules(self):
        self.assertTrue(glob_re("docs/**").fullmatch("docs/a/b.md"))
        self.assertFalse(glob_re("docs/**").fullmatch("xdocs/a"))
        self.assertTrue(glob_re("*.md").fullmatch("README.md"))
        self.assertFalse(glob_re("*.md").fullmatch("a/README.md"))      # root only
        self.assertTrue(glob_re("**/*.py").fullmatch("a/b/c.py"))
        self.assertTrue(glob_re("**/*.py").fullmatch("c.py"))
        self.assertTrue(glob_re("src/*.ts").fullmatch("src/a.ts"))
        self.assertFalse(glob_re("src/*.ts").fullmatch("src/a/b.ts"))
        self.assertFalse(glob_re("a.b").fullmatch("axb"))               # dots are literal

    def test_skip_and_select(self):
        self.assertTrue(skip_by_paths(["docs/a", "x.md"], ("docs/**", "*.md")))
        self.assertFalse(skip_by_paths(["docs/a", "src/x"], ("docs/**", "*.md")))
        self.assertFalse(skip_by_paths([], ("docs/**",)))
        self.assertFalse(skip_by_paths(["a"], ()))
        j = parse(GOOD).jobs[1]
        self.assertTrue(job_selected(["src/a.py"], j)); self.assertFalse(job_selected(["app.txt"], j))

    def test_change_note(self):
        r = NoteRules(ci_config_paths=(JOBFILE,), basename_patterns=("package.json",))
        self.assertEqual(change_note([JOBFILE], "pr-1", r), "[main's CI steps used, PR edits CI config] ")
        self.assertEqual(change_note(["a/package.json"], "pr-1", r), "[PR edits package.json] ")
        self.assertEqual(change_note([JOBFILE, "package.json"], "main", r), "")
        self.assertEqual(change_note(["x"], "pr-1", r), "")


if __name__ == "__main__":
    unittest.main()
