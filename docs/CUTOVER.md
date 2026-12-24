# Cutover: noospire-local-ci.service → noosforge-ci

Nothing here has been run. The new bot **refuses to run** (`run-once`, `daemon`, `check`, `release-check` without `--dry-run`) while
`noospire-local-ci.service` is active or any process runs `local_ci.py`, and `check-config` reports that as an error; there is no
override. It also refuses a second instance on the same data directory. Every step is the owner's decision. Both bots can be **installed** side by side (different
data directories, container names and labels), but they must not **both run** for the same repo: each would post its own
statuses and run every job twice.

## 0. Before touching anything

```
cd /path/to/noosforge-ci            # the new repository, clean checkout (no remote needed)
sh install.sh                       # new version under ~/.local/share/noosforge-ci/bin/versions/, swaps bin/current (starts nothing)
mkdir -p ~/.config/noosforge-ci
cp config/config.example.toml ~/.config/noosforge-ci/config.toml
```

In the config keep only the noospire repo enabled (`profile = "noospire"`, `context_prefix = "local-ci"`); leave the
`noosforge-ci` repo `enabled = false` until it has a `.noosforge-ci.toml` on main.

Optional rehearsal while the old bot still runs (posts nothing, records no state, still takes the heavy lock, so it
queues behind real jobs):

```
python3 ~/.local/share/noosforge-ci/bin/current/noosforge-ci run-once --repo Noosforge-Laboratory/noospire --dry-run
```

## 1. Stop the old bot

```
systemctl --user status noospire-local-ci.service       # let a running job finish if you can
systemctl --user stop noospire-local-ci.service         # its containers are removed on SIGTERM; do not disable it yet
```

Now validate the config (this is the first moment `check-config` can report no error, because the old bot is stopped):

```
python3 ~/.local/share/noosforge-ci/bin/current/noosforge-ci check-config
```

Leave its unit file, `~/.local/share/noospire/local-ci` and `~/.cache/noospire-ci` exactly as they are: they are the rollback.

## 2. Install the new bot

```
mkdir -p ~/.config/systemd/user
cp deploy/noosforge-ci.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now noosforge-ci.service
# optional: cp deploy/noosforge-ci-serve.service ~/.config/systemd/user/ && systemctl --user enable --now noosforge-ci-serve.service
```

After any later `sh install.sh` (a new version), restart the service: `systemctl --user restart noosforge-ci.service`. A running
daemon keeps using the version it started from; the newest three versions are kept.

## 3. Watch one cycle

```
journalctl --user -u noosforge-ci -f
python3 ~/.local/share/noosforge-ci/bin/current/noosforge-ci status
# status page: http://127.0.0.1:8765/
```

Expect: the new bot has its own empty state, so it checks every open PR head and the head of `main` **once more** (the
statuses `local-ci/dash` and `local-ci/runner` are posted again with the same names). Check that the first job ends with the
same results as the old bot's last run, that `docker ps -a --filter label=noosforge-ci=1` is empty between jobs, and that
nothing remains under `~/.local/share/noosforge-ci/repos/*/work/`.

## 4. Roll back (any time)

```
systemctl --user disable --now noosforge-ci.service
systemctl --user start noospire-local-ci.service
```

The old bot continues from its own state file. Statuses the new bot already posted stay on those commits (they have the
same names); the old bot will simply post fresh ones for any head it has not recorded.

## 5. Later, once the new bot has run cleanly for a while

- Open a **noospire PR** that removes `tools/local-ci/` (and its mentions in docs), and optionally adds a `.noosforge-ci.toml`
  to noospire to replace the built-in profile (then drop `profile = "noospire"`).
- Then, if you want: `systemctl --user disable noospire-local-ci.service`, delete
  `~/.config/systemd/user/noospire-local-ci.service`, and remove `~/.cache/noospire-ci` and `~/.local/share/noospire/local-ci`.
  Do this only after the PR is merged and you no longer want the rollback.
