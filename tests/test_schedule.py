import datetime
import time
import unittest

from noosforge_ci import notify
from noosforge_ci.config import ConfigError, Host, NotifyCfg
from noosforge_ci.jobfile import last_slot, parse_jobfile
from noosforge_ci.state import State
from tests.helpers import Base, DIGEST

FILE = f'''
[job.check]
image = "{DIGEST}"
commands = ["python -m pytest -q"]

[job.nightly]
image = "{DIGEST}"
commands = ["python slow.py"]
schedule = "daily 03:00"
only_scheduled = true
'''


class Slots(unittest.TestCase):
    def test_last_slot(self):
        at = datetime.datetime
        wed = at(2026, 12, 30, 12, 0)
        for s, want in (("daily 03:00", at(2026, 12, 30, 3)), ("daily 12:00", at(2026, 12, 30, 12)), ("daily 12:01", at(2026, 12, 29, 12, 1)),
                        ("wed 11:00", at(2026, 12, 30, 11)), ("wed 13:00", at(2026, 12, 23, 13)), ("thu 03:00", at(2026, 12, 24, 3))):
            self.assertEqual(last_slot(s, wed), want.timestamp(), s)

    def test_job_file(self):
        self.assertEqual([(j.schedule, j.only_scheduled) for j in parse_jobfile(FILE, Host()).jobs], [(None, False), ("daily 03:00", True)])
        for bad in ('schedule = "03:00"', 'schedule = "daily 24:00"', 'schedule = ""', 'schedule = "* * * * *"', "only_scheduled = true"):
            with self.assertRaises(ConfigError):
                parse_jobfile(f'[job.a]\nimage = "{DIGEST}"\ncommands = ["x"]\n{bad}', Host())


class Scheduled(Base):
    jobfile = FILE

    def state(self):
        return State(self.host.paths(self.repo).state_file)

    def overdue(self):
        self.state().set_map("scheduled", "nightly", time.time() - 2 * 86400)

    def finals(self, name):
        return [p["state"] for p in self.posts() if p["context"] == self.ctx(name) and p["state"] != "pending"]

    def test_waits_for_its_time_then_runs_once_on_the_same_commit(self):
        self.bot().run_once(); self.bot().run_once()
        self.assertEqual((self.finals("check"), self.finals("nightly")), (["success"], []))      # not for the commit, not on first sight
        self.overdue(); self.bot().run_once(); self.bot().run_once()
        self.assertEqual((self.finals("check"), self.finals("nightly")), (["success"], ["success"]))
        rec = self.state().data["checked"][self.main]
        self.assertEqual((rec["kind"], set(rec["results"])), ("main", {self.ctx("check"), self.ctx("nightly")}))

    def test_deferred_is_tried_again(self):
        self.bot().run_once(); self.overdue()
        self.host.disk_free = lambda p: 0
        self.bot().run_once(); self.assertEqual(self.finals("nightly"), [])
        self.host.disk_free = lambda p: 100 * 2**30
        self.bot().run_once(); self.assertEqual(self.finals("nightly"), ["success"])

    def test_infrastructure_errors_stop_after_three_and_blame_only_the_scheduled_job(self):
        self.bot().run_once(); self.overdue(); self.scenario(docker_125=True)
        for _ in range(5):
            self.bot().run_once()
        self.assertEqual((self.finals("check"), self.finals("nightly")), (["success"], ["error"]))

    def test_a_run_that_killed_the_bot_does_not_loop(self):
        self.bot().run_once(); self.overdue(); st = self.state()
        for _ in range(3):
            with st.txn():
                st.data["running"][self.main] = {"kind": "schedule", "pid": 2**22 + 5, "start": 1, "at": "x"}
            self.rbot().recover_markers()
        self.bot().run_once(); self.assertEqual(self.finals("nightly"), [])

    def test_a_new_commit_is_checked_first(self):
        self.bot().run_once(); self.overdue(); new = self.advance_main({"a.py": "1"}); self.bot().run_once()
        done = [p["path"][-40:] for p in self.posts() if p["context"] == self.ctx("nightly") and p["state"] == "success"]
        self.assertEqual(done, [new])

    def test_told_apart_from_the_branch(self):
        sent = []
        (self.tmp / "hook").write_text("https://hooks.example/x"); (self.tmp / "hook").chmod(0o600)
        self.host.notify = NotifyCfg(webhook_url_file=self.tmp / "hook", post=lambda u, p: sent.append(p))
        self.bot().run_once(); self.overdue(); self.scenario(steps={"slow.py": [1, "no"]}); self.bot().run_once()
        self.advance_main({"a.py": "1"}); self.bot().run_once()           # the commit is green, the nightly job stays red
        self.assertEqual([(p["target"], p["state"]) for p in sent], [("schedule:nightly", "red")])
        self.assertIn("scheduled job nightly: red", sent[0]["text"])
        self.scenario(); self.overdue(); self.bot().run_once()
        self.assertEqual([p["state"] for p in sent], ["red", "green"])

    def test_by_hand(self):
        self.rbot().check("main", only="nightly"); self.assertEqual((self.finals("check"), self.finals("nightly")), ([], ["success"]))


if __name__ == "__main__":
    unittest.main()
