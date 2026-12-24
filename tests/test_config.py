import unittest
from pathlib import Path

from noosforge_ci.config import ConfigError, parse_config, Host, FORBIDDEN_DIRS, HOME

ROOT = Path(__file__).resolve().parent.parent
GOOD = '''
[bot]
interval = 90
data_dir = "~/.local/share/noosforge-ci"
[limits]
memory = "2560m"
cpus = "2"
[gates]
lock_file = "~/.cache/tmp/noospire-heavy.lock"
[[repo]]
name = "Noosforge-Laboratory/noospire"
context_prefix = "local-ci"
profile = "noospire"
[[repo]]
name = "Noosforge-Laboratory/noosforge-ci"
comment = true
'''


class ConfigValidation(unittest.TestCase):
    def test_example_file_is_valid(self):
        h = parse_config((ROOT / "config/config.example.toml").read_text())
        self.assertEqual([r.name for r in h.repos], ["Noosforge-Laboratory/noospire", "Noosforge-Laboratory/noosforge-ci"])
        self.assertEqual(h.repos[0].profile, "noospire")
        self.assertEqual(h.repos[0].context_prefix, "local-ci")
        self.assertFalse(h.repos[0].comment)             # OFF by default
        self.assertIsNone(h.app)                          # App mode off unless configured

    def test_good_config_and_defaults(self):
        h = parse_config(GOOD)
        self.assertEqual(h.interval, 90)
        self.assertEqual(h.repos[1].comment, True)
        self.assertEqual(h.repos[1].context_prefix, "noosforge-ci")
        self.assertEqual(h.repos[1].allow_authors, ("dependabot[bot]",))
        self.assertEqual(str(h.data_dir), str(HOME / ".local/share/noosforge-ci"))
        self.assertEqual(h.min_free_gb, 8.0); self.assertEqual(h.mem_need_mb, 1200)

    def bad(self, text, frag):
        with self.assertRaises(ConfigError) as cm:
            parse_config(text)
        self.assertIn(frag, str(cm.exception))

    def test_unknown_keys_are_refused_everywhere(self):
        self.bad("surprise = 1", "unknown key")
        self.bad("[bot]\nspeed = 9", "[bot]: unknown key")
        self.bad("[limits]\nram = 1", "[limits]: unknown key")
        self.bad("[gates]\nx = 1", "[gates]: unknown key")
        self.bad('[[repo]]\nname = "a/b"\ntoken = "x"', "unknown key")
        self.bad("[serve]\nhost = '0.0.0.0'", "[serve]: unknown key")        # the bind address is not configurable

    def test_types_and_ranges(self):
        self.bad("[bot]\ninterval = 5", "must be >=")
        self.bad('[bot]\ninterval = "fast"', "expected int")
        self.bad('[limits]\nmemory = "lots"', "bad memory size")
        self.bad('[limits]\ncpus = "many"', "cpus")
        self.bad("[limits]\nstep_timeout = 9000\njob_timeout = 100", "step_timeout must not exceed")
        self.bad("[gates]\nmin_free_gb = 4\nkill_free_gb = 5", "kill thresholds")
        self.bad("[serve]\nport = 80", "must be >=")
        self.bad("not toml [", "not valid TOML")

    def test_repo_validation(self):
        self.bad('[[repo]]\nname = "nope"', "owner/repo")
        self.bad('[[repo]]\nname = "a/b"\ncontext_prefix = "bad prefix"', "context_prefix")
        self.bad('[[repo]]\nname = "a/b"\nprofile = "magic"', "profile")
        self.bad('[[repo]]\nname = "a/b"\n[[repo]]\nname = "A/B"', "twice")
        self.bad('[[repo]]\nname = "a/b"\ndefault_branch = "../x"', "default_branch")
        self.bad('[[repo]]\nname = "a/b"\ncomment = "yes"', "expected bool")

    def test_never_touches_the_running_bots_directories(self):
        for bad in FORBIDDEN_DIRS:
            self.bad(f'[bot]\ndata_dir = "{bad}"', "old noospire local-ci bot")
            self.bad(f'[bot]\ndata_dir = "{bad}/sub"', "old noospire local-ci bot")
        self.bad(f'[bot]\ndata_dir = "{HOME}/.local/share/noospire"', "old noospire local-ci bot")

    def test_app_config(self):
        h = parse_config('[github_app]\napp_id = 12\nprivate_key_file = "~/k.pem"')
        self.assertEqual(h.app.app_id, 12)
        self.assertNotIn("k.pem", repr(h.app))                      # the path never shows up in logs
        self.bad('[github_app]\napp_id = 12', "both required")
        self.bad('[github_app]\napp_id = 12\nprivate_key_file = "k"\napi_url = "http://x"', "https")
        self.bad('[github_app]\napp_id = 12\nprivate_key_file = "k"\nkey = "inline secret"', "unknown key")

    def test_default_host_values_are_the_reviewed_ones(self):
        h = Host()
        self.assertEqual((h.memory, h.cpus, h.pids, h.step_timeout, h.job_timeout), ("2560m", "2", 2048, 2700, 5400))
        self.assertFalse(h.allow_unpinned_images)


if __name__ == "__main__":
    unittest.main()
