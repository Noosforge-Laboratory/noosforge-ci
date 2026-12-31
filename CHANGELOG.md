# Changelog

All notable changes to noosforge-ci are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org).

## [Unreleased]

### Added
- A pass is used again for another commit with exactly the same files, for example on the default branch after a merge. `reuse_hours` per repo, `0` turns it off.
- `job_file` in the host config: checks for a repository that has no `.noosforge-ci.toml` of its own.
- Ready-made job files for the Noosforge repositories in `config/jobs/`.
- Messages on Telegram or a webhook (plain JSON, Discord, Slack) when a check turns red and when it is green again. Off by default; `notify-test` sends a test.
- `schedule` for a job: run it every day or on one day of the week, also when nothing changed.
- `matrix` for a job: the same commands with several images or names, for example two Python versions.

## [0.1.0] - 2026-12-29

First release.

### Added
- Checks for the open pull requests and default branch of several repositories, in locked-down Docker containers.
- Results as commit statuses, or as GitHub App check runs.
- Read-only status page on 127.0.0.1.
- `release-check`, which builds the default branch and writes a deploy plan without deploying.

### Not tested yet
- GitHub App mode against live GitHub.
