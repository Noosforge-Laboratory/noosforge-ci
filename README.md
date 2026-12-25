# noosforge-ci

A self-hosted CI check bot for the Noosforge-Laboratory GitHub organization. It works like a small GitHub bot for
**several repositories**, so no project needs GitHub Actions (and no Actions minutes or billing).

It runs on one Linux machine, polls the open PRs and the default branch of every configured repo, runs the checks in
locked-down Docker containers and reports the result as **commit statuses** (through the logged-in `gh` CLI) or, optionally,
as **GitHub App check runs**. A local, read-only **status page** shows the queue, running jobs, recent results and logs.
A **`release-check`** job builds the default branch and writes a deploy **plan**; it never deploys anything.

Python 3.11+, standard library only (plus `git`, `docker`, `gh` and, for App mode, `openssl`).

> Extracted from noospire `tools/local-ci` at commit `c92259f` (copied, not a subtree: this repository starts a fresh
> history). The built-in `noospire` profile reproduces that bot's jobs exactly; `tests/test_parity.py` proves it by running
> the old bot (kept verbatim in `tests/fixtures/legacy_local_ci.py`) and this one side by side.

## Safety

PR code is untrusted. The machine also runs live services. Every property of the reviewed noospire bot is kept:

- **Containers.** Every step runs in a throw-away `docker --context default` container: read-only root, `--cap-drop ALL`,
  `no-new-privileges`, `--user 1000:1000`, `--pids-limit`, `--memory`, `--cpus`, a `timeout` inside the container, and
  **only the work tree mounted** (no Docker socket, no home directory, no env files).
- **No secrets in containers.** No token of any kind is passed to a container (argv or env). Git and `gh` run on the host.
  Tests check the Docker argv and environment for tokens.
- **Network `none` by default.** A step may ask for `network = "egress"`: it then joins an **egress sidecar** (nftables
  allow-list, no DNS, TCP 443 only to the public addresses of the hosts in `[egress].hosts`, private/CGNAT/loopback ranges rejected first). Before each such step the bot checks that the Docker host
  (`172.17.0.1:22`) is refused with "No route to host".
- **Shared heavy lock** `~/.cache/tmp/noospire-heavy.lock` (the same lock deploys and other agents use) is held for the whole
  job; **one job at a time** for all repos. The bot waits for it in line (a blocking `flock`, bounded by `lock_wait`), like
  the `flock -w` users; at start-up it only tries once and never waits. Each job removes leftover `noosforge-ci=1` containers
  right after it gets the lock.
- **Gates:** MemAvailable ≥ 1200 MiB (otherwise the job is deferred to a later cycle, not failed); free disk ≥ 8 GB and
  200,000 inodes to start; the running job is killed below 5 GB / 100,000 inodes (checked every 2 s).
- **Time limits:** per step (default 45 min, from the job file or the host cap) and per job (90 min, lock wait excluded).
- **Never the live checkout.** Each repo gets a bot-owned bare mirror and a fresh detached worktree per commit, removed
  after the job. Every file the bot reads from the repo (`.noosforge-ci.toml`, requirement pins) comes from git objects;
  symlinks are refused; every git call is isolated (no user/system git config, no hooks, no LFS filters, no prompts).
- **GitHub writes are limited to statuses** (or check runs in App mode) **and, if you turn it on per repo, one summary
  comment** that is edited in place. The bot never pushes, merges, closes, labels or changes anything else.
- **PR security:** only PRs whose head branch is in **the same repo** (fork PRs are never run), and only by authors with
  write access (`OWNER`/`MEMBER`, `COLLABORATOR` with `write`/`maintain`/`admin` permission, or an allow-listed bot such as
  `dependabot[bot]`). Jobs come from the **default branch's** `.noosforge-ci.toml`, never from the PR, so a PR cannot change
  which checks run. If it edits that file (or a `watch`ed file such as `package.json`) the status says so.
- **Redaction.** Tokens (GitHub, npm, AWS, JWTs, `Authorization:` headers, `user:pass@` URLs, `*_TOKEN=`/`password=` values, private
  keys, and any secret the bot holds in memory) are masked before they reach a log file, a status or the status page.
- **Never runs beside the old bot, never twice.** `run-once`, `daemon`, `check` and `release-check` (not `--dry-run`) refuse
  to start while `noospire-local-ci.service` is active or a process runs `local_ci.py`; `check-config` reports it as an error.
  A second instance on the same `data_dir` is refused (an `flock` on `data_dir/instance.lock`). There is no switch to override either.
- **Trust is re-checked.** A collaborator's permission is cached for at most 300 s and an API error is never cached: an error
  means "unknown", so the PR is skipped for that poll with nothing posted. Just before a PR's code is checked out (after the lock
  and memory waits) the PR is read again with no cache: still open, same head, same repository, author still allowed. If anything
  changed, the job is dropped silently and the next poll queues the current head.
- **Never touches the old bot.** Container names (`nfci-…`) and label (`noosforge-ci=1`) differ from the old bot's, and
  the config refuses a `data_dir` that overlaps `~/.local/share/noospire/local-ci` or `~/.cache/noospire-ci`.

Residual risks are the same as the old bot's and are stated in its README: the egress allow-list works on CDN addresses
(another site behind the same CDN address is reachable by IP, but there is no DNS and nothing sensitive is mounted); a PR
can still change its *own* tests and scripts, so a human reads the diff; a bind mount has no hard disk quota (the bot kills
the job when free space drops).

## Install

The repository installs nothing by itself. The service runs a **copy** of the bot.

```
sh install.sh                      # refuses on uncommitted changes; copies the working tree to a NEW version under ~/.local/share/noosforge-ci/bin/versions/ and swaps the `current` symlink
mkdir -p ~/.config/noosforge-ci
cp config/config.example.toml ~/.config/noosforge-ci/config.toml    # edit it
python3 ~/.local/share/noosforge-ci/bin/current/noosforge-ci check-config
```

Then, only when you decide (see [docs/CUTOVER.md](docs/CUTOVER.md) when replacing the noospire bot):

```
mkdir -p ~/.config/systemd/user && cp deploy/noosforge-ci.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now noosforge-ci.service
journalctl --user -u noosforge-ci -f
# optional status page: cp deploy/noosforge-ci-serve.service ... ; enable --now noosforge-ci-serve.service
```

Each install is a new directory `bin/versions/<time>-<commit>` and an atomic swap of `bin/current`; the newest three versions are
kept, so the helper files a running daemon has mounted never disappear. **A running service keeps using its own version until it
is restarted: run `systemctl --user restart noosforge-ci.service` after every install.** No git remote is needed to install.

Optional unit hardening (`ProtectSystem=strict` with `ReadWritePaths=` for the data dir, the tmp dir and the lock file) is
**untested** and not enabled; try it on your own machine before relying on it, since `gh`, `docker` and `git` need their own config and sockets.

Needs: `git`, `docker` (context `default`), a logged-in `gh` that can read the repos and write statuses, the pinned
images present locally (pull them once), the egress sidecar image (see `[egress].image`), and `openssl` for App mode.

## Commands

```
noosforge-ci [--config FILE] run-once [--repo OWNER/REPO] [--dry-run]   # check every unchecked head, then exit
noosforge-ci daemon [--dry-run]                                         # run-once every [bot].interval (the systemd unit)
noosforge-ci serve [--port N]                                           # read-only status page on 127.0.0.1
noosforge-ci status                                                     # recent results per repo
noosforge-ci check OWNER/REPO <sha|PR#|main> [--full] [--only JOB] [--dry-run]
noosforge-ci release-check OWNER/REPO [--base SHA] [--dry-run]          # build main and write a deploy plan
noosforge-ci check-config                                               # validate the config, change nothing
noosforge-ci selftest-net                                               # prove the sandbox network rules (takes the heavy lock)
```

`--dry-run` posts nothing (no status, check run or comment) and records no state; logs are still written. Environment:
the config path defaults to `~/.config/noosforge-ci/config.toml`.

## Host config

`~/.config/noosforge-ci/config.toml` (example with every key: [config/config.example.toml](config/config.example.toml);
unknown keys are errors):

| Table | Keys |
| --- | --- |
| `[bot]` | `interval`, `data_dir` (default `~/.local/share/noosforge-ci`), `tmpdir`, `log_days`, `gh`, `docker`, `git` |
| `[serve]` | `port` (the bind address is always 127.0.0.1) |
| `[limits]` | `memory`, `cpus`, `pids`, `step_timeout`, `job_timeout`: defaults **and** the most a repo's job file may ask for |
| `[gates]` | `lock_file`, `lock_wait`, `mem_need_mb`, `mem_wait_max`, `min_free_gb`, `kill_free_gb`, `min_free_inodes`, `kill_free_inodes` |
| `[egress]` | `hosts`, `image`, `bridge_probe`, `probe_image`, `allow_unpinned_images` |
| `[github_app]` | optional, see below |
| `[[repo]]` | `name`, `context_prefix`, `profile` (`none`/`noospire`), `comment` (default `false`), `allow_authors`, `default_branch`, `enabled` |

Per repo, the data directory holds `repos/<owner>__<repo>/{mirror.git,work/,logs/,plans/,state.json}`.
Status contexts are `<context_prefix>/<job>` (`local-ci/dash` for noospire, `noosforge-ci/test` for this repo).

## Job file `.noosforge-ci.toml` (in the target repo)

```toml
version = 1
paths_ignore = ["docs/**", "*.md"]       # a change touching only these is a success with "docs-only change, checks skipped"
watch = ["package.json"]                 # edits to these show up in the status ("PR edits package.json")

[job.test]
image = "node@sha256:94e2ee3f…"          # pinned by digest (required unless the host allows unpinned images)
commands = [
  { run = "npm ci --no-audit --no-fund", network = "egress" },   # a command is a string or { run, network }
  "npm test",
]
workdir = "apps/web"                     # default "."
paths = ["apps/web/**"]                  # run only when a changed file matches (default: always)
network = "none"                         # default for commands: "none" or "egress"
timeout = 1200                           # seconds per step; at most the host's [limits].step_timeout
memory = "2g"                            # at most the host's [limits].memory
cpus = "2"                               # at most the host's [limits].cpus
```

The file is validated strictly: unknown keys, bad names, unpinned images, limits above the host's, absolute or `..`
paths are all errors. An invalid file on the default branch gives a `<prefix>/config` status of `error` with the reason (never a
silent pass). Globs: `*` does not cross `/`, `**` does; `*.md` therefore matches only root-level files.

On the default branch the changed files are those of every commit since the last main commit the bot fully checked (when it is an
ancestor of the head; otherwise the head commit alone), so a docs-only head commit cannot hide an unchecked code commit before it.
If a profile's required input (e.g. `runner/requirements.txt`) exists on the default branch but is missing at the head, the job
fails with `required file missing: <path>` instead of reporting a skipped success.

A repo with **no** `.noosforge-ci.toml` falls back to the built-in profile named in the config (`profile = "noospire"`), or
has no jobs (`profile = "none"`: nothing is posted).

### The `noospire` profile

Same jobs as the old bot: `local-ci/dash` (Node 24, `apps/dash`: `npm ci`, `typecheck`, vitest ×2 with `--maxWorkers=2`,
build + build:admin) and `local-ci/runner` (Python 3.12: `pip install` of the runner requirements plus pinned pytest, then
`pytest runner/tests`), the same images, limits and docs-only rule. Use `context_prefix = "local-ci"`.

## release-check (the CD part, made safe)

Add a `[release]` table to the job file. For commits of the default branch the bot builds the artifacts in the sandbox
and writes a **deploy plan**:

```toml
[release]
image = "node@sha256:…"
commands = ["npm ci --no-audit --no-fund", "npm run build"]    # build only; deploy-looking commands are refused
migrations_glob = "backend/migrations/*.sql"
artifacts = ["apps/dash/dist/**"]                              # listed (size + sha256) in the plan
rollback_prefix = "rollback"
[release.parts]
migrations   = ["backend/migrations/**"]
web_bundles  = ["apps/dash/**"]
runner_image = ["runner/**"]
```

The plan (JSON in `plans/<sha>.json`, shown on the status page, summarised in the `<prefix>/release` status) says which
parts changed since the last release-checked commit (or `--base`), the new and total migrations, the **rollback names to
use** (`rollback-<date>-<sha8>-<part>`) and the built artifacts.

**It never deploys anything.** There is no deploy code in the bot, the release job runs inside the same sandbox as every
other job (no secrets, no production access), and commands such as `deploy`, `wrangler`, `git push`, `docker push`,
`kubectl`, `ssh` are refused at validation. Production deploys stay **manual and need the owner's approval**.

## Reporting

- **Commit statuses** (default): `pending` → `success`/`failure`/`error`, descriptions cut to 140 characters, e.g.
  `step 4/5 failed: npx vitest run … (exit 1, 5 passed, 2 failed) in 150s`. Full logs stay on the machine.
- **Summary comment** (`comment = true` per repo, **off by default**): one comment per PR, created once and then edited in
  place, with a table of job, result, duration and log id. No @-mentions and no log text. It only ever edits a comment
  that starts with the bot's marker *and* was written by the bot's own login.

## GitHub App mode (optional, off unless configured)

With an App id and a private-key **file path**, the bot reports through the Checks API (check runs with a summary: job,
result, duration, log id) instead of statuses. The bot only passes the path to `openssl dgst -sign` to sign a short-lived JWT; it
never reads, logs, copies or prints the key, and redacts the tokens it receives. Without `[github_app]` it uses `gh` statuses.

What the owner does:

1. GitHub → *Settings → Developer settings → GitHub Apps → New GitHub App* (for the organization). Name it, untick
   *Webhook → Active*. Permissions: **Repository → Checks: Read & write**, **Pull requests: Read**, **Metadata: Read**
   (add **Issues: Read & write** only if you turn on `comment`). Install only on the organization.
2. Note the **App ID**. *Generate a private key*: a `.pem` is downloaded.
3. Move it to `~/.config/noosforge-ci/app-key.pem` and `chmod 600` it.
4. *Install App* on the repositories you want.
5. Add to the config:
   ```toml
   [github_app]
   app_id = 123456
   private_key_file = "~/.config/noosforge-ci/app-key.pem"
   ```
   and run `noosforge-ci check-config` (it checks that the file exists, without reading it), then restart the service.

Note: in App mode the checks appear as check runs named like the contexts; branch protection must require those names.
PR discovery still uses `gh` (read-only calls). App mode is covered by tests against a fake GitHub transport, a real `openssl`
signature check and a fake API; it has **not** been exercised against live GitHub yet.

## Status page

`noosforge-ci serve` binds to **127.0.0.1 only** (the address is not configurable), answers GET/HEAD only (other methods → 405),
checks the `Host` header (DNS-rebinding guard), sends a strict CSP and serves logs with tokens redacted.
`/` overview (queue, running, recent results per repo), `/repo/<slug>`, `/log/<slug>/<sha>`, `/plan/<slug>/<sha>`,
`/api/status` (JSON), `/healthz`.

## Cutover from the noospire bot

See [docs/CUTOVER.md](docs/CUTOVER.md): stop `noospire-local-ci.service`, install this bot, watch one cycle, roll back by
restarting the old unit, later remove `tools/local-ci` from noospire in a PR.

## Development

```
./run_tests.sh                      # all unit tests: fake GitHub API, stub docker on PATH, no network, no real Docker
python3 -m unittest tests.test_parity -v
# one optional real-Docker smoke run (alpine echo, --network none, 256m), under the shared lock, needs >= 1200 MiB free:
flock ~/.cache/tmp/noospire-heavy.lock python3 tests/smoke_docker.py
```

The repository checks itself with its own [.noosforge-ci.toml](.noosforge-ci.toml) (the tests that need no `git`; run `./run_tests.sh` for the full suite).
Updating pinned images: pull, read the digest (`docker --context default image inspect <tag> --format '{{index .RepoDigests 0}}'`),
update the job files / `jobfile.py`, run `selftest-net` and one `check … --dry-run --full`.

## License

Apache-2.0 (see [LICENSE](LICENSE)).
