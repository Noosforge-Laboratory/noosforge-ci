<a id="top"></a>

<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Noosforge-Laboratory/.github/main/profile/assets/logo-dark.png">
  <img src="https://raw.githubusercontent.com/Noosforge-Laboratory/.github/main/profile/assets/logo-light.png" alt="Noosforge" width="96">
</picture>

<h1>noosforge-ci</h1>

<p><b>A self-hosted CI check bot for several GitHub repositories</b></p>

<p>It runs checks in locked-down Docker containers on one Linux machine<br>and reports them as commit statuses. No GitHub Actions needed.</p>

<p>
<img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+">
<img src="https://img.shields.io/badge/dependencies-standard_library_only-30302f?style=flat-square" alt="dependencies standard library only">
<img src="https://img.shields.io/badge/Docker-sandbox-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Docker sandbox">
<img src="https://img.shields.io/badge/GitHub-commit_statuses-181717?style=flat-square&logo=github&logoColor=white" alt="GitHub commit statuses">
<a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-2EAD33?style=flat-square" alt="license Apache-2.0"></a>
</p>

<p>
<a href="#install"><b>Install</b></a> · <a href="#usage"><b>Usage</b></a> · <a href="#architecture"><b>Architecture</b></a> · <a href="docs/REFERENCE.md"><b>Reference</b></a> · <a href="#documentation"><b>Documentation</b></a> · <a href="README.vi.md"><b>Tiếng Việt</b></a>
</p>

</div>

---

> **Status:** v0.1. GitHub App mode is tested against a stand-in for GitHub, not against live GitHub yet.

> **Author:** Nguyễn Huỳnh Đăng Nhựt ([@nhdnhut](https://github.com/nhdnhut))

> **Why we built it**
>
> Many Noosforge projects need checks on every pull request, without spending Actions minutes or depending on billing. This bot does that on a machine we already have, and treats pull request code as untrusted.

![Status page: checked commits, results and logs of several repositories](docs/images/status-page.png)

A real screenshot of the status page, with results from Noosforge repositories.

## Features

| Part | What it does |
|---|---|
| **Several repositories** | Watches the open PRs and the default branch of every configured repo |
| **Job files** | Each repo keeps its checks in `.noosforge-ci.toml`. For a repo without one, the bot can use a file kept on its own machine; examples are in [config/jobs](config/jobs) |
| **Matrix** | One job with several versions, for example Python 3.12 and 3.14, each with its own result |
| **Schedule** | A job can also run every day or once a week at a set time, for example to find a dependency that broke |
| **Sandbox** | Throw-away containers with a read-only root, no secrets and, by default, no network |
| **Reporting** | Commit statuses, or GitHub App check runs if you turn them on |
| **Messages** | Telegram or a webhook (Discord, Slack, JSON) when a check turns red and when it is green again; off by default |
| **Status page** | Queue, running jobs, results and logs; read only |
| **`release-check`** | Builds the default branch and writes a deploy plan. It **never deploys anything** |

## Architecture

```mermaid
flowchart LR
  gh["GitHub<br/>PRs, default branch"] -- "gh" --> bot["Bot"]
  bot --> tree["Fresh worktree per commit"]
  tree --> box["Locked-down container"]
  box -- "only if a step needs it" --> eg["Egress sidecar"]
  bot -- "commit status" --> gh
  bot --> page["Status page<br/>127.0.0.1"]
```

| Layer | Implementation |
|---|---|
| Bot | Python 3.11 or newer, standard library only |
| GitHub | The logged-in `gh` command, or a GitHub App |
| Source | A bare mirror owned by the bot, one new worktree per commit |
| Sandbox | Docker, one job at a time |
| Network | An nftables allow-list, TCP 443 only |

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

## Usage

```
noosforge-ci [--config FILE] run-once [--repo OWNER/REPO] [--dry-run]   # check every unchecked head, then exit
noosforge-ci daemon [--dry-run]                                         # run-once every [bot].interval (the systemd unit)
noosforge-ci serve [--port N]                                           # read-only status page on 127.0.0.1
noosforge-ci status                                                     # recent results per repo
noosforge-ci check OWNER/REPO <sha|PR#|main> [--full] [--only JOB] [--dry-run]
noosforge-ci release-check OWNER/REPO [--base SHA] [--dry-run]          # build main and write a deploy plan
noosforge-ci check-config                                               # validate the config, change nothing
noosforge-ci notify-test                                                # send one test message to every configured channel
noosforge-ci selftest-net                                               # prove the sandbox network rules (takes the heavy lock)
```

`--dry-run` posts nothing (no status, check run or comment) and records no state; logs are still written. Environment:
the config path defaults to `~/.config/noosforge-ci/config.toml`.

## Limits

- The machine must be on and have Docker. Only one job runs at a time.
- Pull requests from forks are never run.
- A pull request can still change its own tests and scripts, so a person has to read the diff.
- The network allow-list works on CDN addresses: another site behind the same address can be reached by IP.
- There is no hard disk limit per job; the bot stops a job when free space drops too low.

## Documentation

| Document | Content |
|---|---|
| [Reference](docs/REFERENCE.md) | Safety, configuration, job file, release-check, GitHub App mode, status page, development |
| [Moving from the noospire bot](docs/CUTOVER.md) | Steps to replace the old bot |
| [config.example.toml](config/config.example.toml) | An example with every key |
| [Changelog](CHANGELOG.md) | What changed in each version |

## Contributing

Read the [contributing guide](https://github.com/Noosforge-Laboratory/.github/blob/main/CONTRIBUTING.md).

Run `./run_tests.sh` before you open a pull request. The tests use a stand-in for GitHub and Docker and need no network.

## Security

Pull request code is untrusted. Read [Safety](docs/REFERENCE.md#safety) before you install. Please do not open a public issue for a security problem. Read the [security policy](https://github.com/Noosforge-Laboratory/.github/blob/main/SECURITY.md).

## License

[Apache-2.0](LICENSE).

---

<p align="center"><sub>Built by <b><a href="https://github.com/Noosforge-Laboratory">Noosforge</a></b> · <a href="#top">Back to top ↑</a></sub></p>
