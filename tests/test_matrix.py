import unittest

from noosforge_ci.config import ConfigError, Host
from noosforge_ci.jobfile import parse_jobfile
from tests.helpers import Base, DIGEST

A, B = DIGEST, DIGEST[:-1] + "3"
FILE = f'''
[job.test]
commands = [{{ run = "pip install {{matrix}}", network = "egress" }}, "python -m pytest -q"]
[job.test.matrix]
py312 = "{A}"
py314 = "{B}"

[job.lib]
image = "{A}"
matrix = ["core", "web"]
commands = ["python -m pytest -q tests/{{matrix}}"]
'''


class Parse(unittest.TestCase):
    def test_variants(self):
        jobs = {j.name: j for j in parse_jobfile(FILE, Host()).jobs}
        self.assertEqual(list(jobs), ["test-py312", "test-py314", "lib-core", "lib-web"])
        self.assertEqual([jobs["test-py312"].image, jobs["test-py314"].image, jobs["lib-web"].image], [A, B, A])
        self.assertEqual([(s.run, s.network) for s in jobs["test-py314"].steps], [("pip install py314", "egress"), ("python -m pytest -q", "none")])
        self.assertEqual(jobs["lib-web"].steps[0].run, "python -m pytest -q tests/web")

    def test_a_plain_job_keeps_the_text(self):
        self.assertEqual(parse_jobfile(f'[job.a]\nimage="{A}"\ncommands=["echo {{matrix}}"]', Host()).jobs[0].steps[0].run, "echo {matrix}")

    def test_refused(self):
        img = f'image = "{A}"\n'
        for bad, frag in ((img + "matrix = []", "1 to 8"), (img + f"matrix = {[f'v{i}' for i in range(9)]}", "1 to 8"),
                          (img + 'matrix = ["a", "a"]', "different"), (img + 'matrix = ["a;rm"]', "names are"), (img + 'matrix = "a"', "expected a list"),
                          (img + f'matrix = {{ a = "{A}" }}', "not in both"), ('matrix = { a = "python:3" }', "pinned"), ('matrix = ["a"]', "image"),
                          ('matrix = { a = 1 }', "expected name"), (img + 'matrix = ["b"]\n[job.x-b]\n' + img + 'commands=["y"]', "two jobs")):
            with self.assertRaises(ConfigError, msg=bad) as cm:
                parse_jobfile('[job.x]\ncommands = ["y"]\n' + bad, Host())
            self.assertIn(frag, str(cm.exception))


class Run(Base):
    jobfile = FILE

    def finals(self):
        return {p["context"].split("/")[1]: p["state"] for p in self.posts() if p["state"] != "pending"}

    def test_each_variant_has_its_own_result(self):
        self.scenario(steps={"tests/web": [1, "1 failed in 1.0s"]}); self.bot().run_once()
        self.assertEqual(self.finals(), {"test-py312": "success", "test-py314": "success", "lib-core": "success", "lib-web": "failure"})
        images = [a for call in self.docker_calls() for a in call if a in (A, B)]
        self.assertIn(B, images)

    def test_only_takes_the_job_or_one_variant(self):
        self.rbot().check("main", only="lib"); self.assertEqual(set(self.finals()), {"lib-core", "lib-web"})
        self.rbot().check("main", only="test-py314"); self.assertEqual(set(self.finals()), {"lib-core", "lib-web", "test-py314"})


if __name__ == "__main__":
    unittest.main()
