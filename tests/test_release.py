"""release-check: builds main and writes a deploy PLAN. It never deploys."""
import json
import re
import unittest
from pathlib import Path

from tests.helpers import Base, DIGEST, REPO, git
from noosforge_ci.release import plan_status
import noosforge_ci

RELEASE_FILE = f'''
paths_ignore = ["docs/**", "*.md"]
[job.check]
image = "{DIGEST}"
commands = ["python -m pytest -q"]

[release]
image = "{DIGEST}"
commands = ["npm run build"]
migrations_glob = "migrations/*.sql"
artifacts = ["dist/**"]
rollback_prefix = "rollback"
[release.parts]
migrations = ["migrations/**"]
web = ["web/**"]
runner_image = ["runner/**"]
'''


class Release(Base):
    jobfile = RELEASE_FILE

    def seed(self):
        super().seed()
        for n, c in {"migrations/0001_a.sql": "1", "web/index.js": "w", "runner/Dockerfile": "r", "dist/app.js": "bundle"}.items():
            (self.origin / n).parent.mkdir(parents=True, exist_ok=True); (self.origin / n).write_text(c)

    def plan(self, sha=None):
        sha = sha or self.main
        return json.loads((self.host.paths(self.repo).plan_dir / f"{sha}.json").read_text())

    def test_plan_written_and_posted_as_release_status(self):
        self.bot().run_once()
        plan = self.plan()
        self.assertTrue(plan["deploys_nothing"])
        self.assertEqual(plan["build"]["state"], "success")
        rel = [p for p in self.posts() if p["context"] == "noosforge-ci/release"]
        self.assertEqual([p["state"] for p in rel], ["pending", "success"])
        self.assertIn("nothing deployed", rel[-1]["description"])
        self.assertLessEqual(len(rel[-1]["description"]), 140)
        self.assertEqual(plan["artifacts"][0]["path"], "dist/app.js")
        self.assertEqual(len(plan["artifacts"][0]["sha256"]), 64)

    def test_changed_parts_new_migrations_and_rollback_names(self):
        self.bot().run_once()
        first = self.main
        sha = self.advance_main({"migrations/0002_b.sql": "2", "web/index.js": "w2"}, msg="change")
        self.bot().run_once()
        plan = self.plan(sha)
        self.assertEqual(plan["base"], first)                      # relative to the last release-checked commit
        self.assertEqual(plan["changed_parts"], ["migrations", "web"])
        self.assertFalse(plan["parts"]["runner_image"]["changed"])
        self.assertEqual(plan["migrations"]["new"], ["migrations/0002_b.sql"])
        self.assertEqual(plan["migrations"]["total"], 2); self.assertEqual(plan["migrations"]["latest"], "migrations/0002_b.sql")
        self.assertEqual(set(plan["rollback_names"]), {"migrations", "web"})
        for n in plan["rollback_names"].values():
            self.assertRegex(n, r"^rollback-\d{4}-\d\d-\d\d-%s-(migrations|web)$" % sha[:8])
        desc = [p for p in self.posts() if p["context"] == "noosforge-ci/release"][-1]["description"]
        self.assertIn("migrations, web changed", desc); self.assertIn("1 new migration", desc)

    def test_release_check_command_with_an_explicit_base(self):
        self.bot().run_once()
        base = self.main
        self.advance_main({"runner/Dockerfile": "r2"}, msg="r")
        self.bot().run_once()
        sha = self.advance_main({"web/index.js": "w3"}, msg="w")
        self.bot().repo_bot(REPO).check("main", full=True, only="release", base=base)
        self.assertEqual(set(self.plan(sha)["changed_parts"]), {"web", "runner_image"})
        self.assertEqual(self.plan(sha)["base"], base)

    def test_only_main_gets_a_release_plan(self):
        sha = self.pr_commit(3, {"web/x.js": "x"})
        self.set_gh(main=self.main, prs=[(3, sha)])
        self.bot().run_once()
        self.assertFalse([p for p in self.posts() if p["path"].endswith(sha) and p["context"].endswith("/release")])
        self.assertFalse((self.host.paths(self.repo).plan_dir / f"{sha}.json").exists())

    def test_build_failure_is_a_failure_status_and_still_a_plan(self):
        self.scenario(steps={"npm run build": [1, "build broke"]})
        self.bot().run_once()
        rel = [p for p in self.posts() if p["context"] == "noosforge-ci/release"][-1]
        self.assertEqual(rel["state"], "failure"); self.assertIn("release build failed", rel["description"])
        self.assertEqual(self.plan()["build"]["state"], "failure")
        self.assertEqual(self.plan()["artifacts"], [])

    def test_docs_only_main_commit_gets_no_plan(self):
        self.bot().run_once()
        sha = self.advance_main({"docs/a.md": "d"}, msg="docs")
        self.bot().run_once()
        rel = [p for p in self.posts() if p["path"].endswith(sha) and p["context"] == "noosforge-ci/release"]
        self.assertEqual(rel[-1]["description"], "docs-only change, no release plan")
        self.assertFalse((self.host.paths(self.repo).plan_dir / f"{sha}.json").exists())

    def test_it_never_deploys(self):
        self.bot().run_once()
        allowed = {"run", "ps", "rm", "inspect", "exec", "stats", "logs"}
        for c in self.docker_calls():
            self.assertIn(c[0], allowed, c)
            self.assertNotRegex(" ".join(c), r"\b(push|deploy|wrangler|compose|service|stack|kubectl|systemctl)\b")
        # the only commands that reach containers are the ones from main's job file
        cmds = {c[-1] for c in self.docker_calls() if c[:1] == ["run"] and "timeout" in c}
        self.assertTrue({"python -m pytest -q", "npm run build"} <= cmds)
        # GitHub writes are statuses and nothing else
        self.assertTrue(all("/statuses/" in w["path"] for w in self.gh_writes()))
        # nothing in the plan or the git mirror moved
        self.assertEqual(git("rev-parse", "main", cwd=self.origin), self.main)

    def test_no_deploy_command_exists_in_the_code(self):
        words = re.compile(r"wrangler|kubectl|terraform|docker push|git push|systemctl|npm publish|docker compose up")
        for f in Path(noosforge_ci.__file__).parent.glob("*.py"):
            if f.name == "jobfile.py":                    # holds the deny-list that REFUSES such commands
                continue
            if f.name == "guard.py":                      # one read-only probe: `systemctl --user is-active --quiet <old unit>`
                t = f.read_text()
                self.assertEqual(t.count("systemctl"), 1); self.assertIn('"is-active"', t)
                continue
            self.assertFalse(words.search(f.read_text()), f.name)

    def test_dry_run_writes_no_plan_and_posts_nothing(self):
        self.bot(dry=True).run_once()
        self.assertEqual(self.posts(), [])
        self.assertFalse(self.host.paths(self.repo).plan_dir.exists())

    def test_deploy_like_release_commands_are_refused_at_validation(self):
        self.advance_main({".noosforge-ci.toml": RELEASE_FILE.replace("npm run build", "npx wrangler deploy")}, msg="evil")
        self.bot().run_once()
        errs = [p for p in self.posts() if p["state"] == "error"]
        self.assertTrue(errs and "deploy step" in errs[0]["description"])
        self.assertFalse([c for c in self.docker_calls() if c[:1] == ["run"] and "wrangler" in " ".join(c)])

    def test_plan_status_text(self):
        plan = {"build": {"state": "success", "description": ""}, "changed_parts": [], "migrations": {"new": [], "total": 0}}
        self.assertEqual(plan_status(plan)[0], "success")
        self.assertIn("no deployable change", plan_status(plan)[1])


if __name__ == "__main__":
    unittest.main()
