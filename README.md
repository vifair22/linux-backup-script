# linux-backup

Root-aware backup utility for Linux systems.

## Features

- TOML config with recursive include directories and absolute include files
- Subtractive excludes for files and directory subtrees
- `tar.lz4` archives with preserved metadata and root-relative path mapping
- Post-success retention cleanup (`retain_count`)
- Optional git text snapshots with one commit per backup run

## Install

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Usage

```bash
linux-backup validate-config --config /path/to/config.toml
linux-backup list-scope --config /path/to/config.toml
sudo linux-backup run --dry-run --config /path/to/config.toml
sudo linux-backup run --config /path/to/config.toml
```

## Systemd templates

Template units are provided in `systemd/linux-backup.service` and `systemd/linux-backup.timer`.

- Timer schedule: daily at `03:00` (`OnCalendar=*-*-* 03:00:00`)
- Missed runs: enabled (`Persistent=true`), so a missed run triggers once on next boot/start
- No multi-catchup flood: systemd does not run one job per missed day for this timer

Suggested install:

```bash
sudo install -d -m 700 /etc/linux-backup
sudo install -m 600 /path/to/your/config.toml /etc/linux-backup/config.toml
sudo install -m 600 systemd/linux-backup.env.example /etc/linux-backup/linux-backup.env
sudo install -m 644 systemd/linux-backup.service /etc/systemd/system/linux-backup.service
sudo install -m 644 systemd/linux-backup.timer /etc/systemd/system/linux-backup.timer
sudo systemctl daemon-reload
sudo systemctl enable --now linux-backup.timer
```

## Config notes

- All include/exclude paths must be absolute.
- Include directories are recursive and include hidden files.
- Excludes are subtractive: excluded paths are removed from the resolved include set.
- Archive filenames follow: `YYYYMMDDTHHMMSS-name.tar.lz4`.
- Retention cleanup runs only after successful backup steps.
- Git snapshot mode includes only git-diffable files and skips files larger than `max_file_size_bytes`.
- `git.repo_url` is optional; if empty, git snapshots are kept in the local snapshot repo without pushing.
- `git.committer_name` and `git.committer_email` are applied to the local snapshot repo on every run.
- If `git.repo_url` is set, the tool enforces `git.remote_name` URL each run and pushes with upstream tracking.
- `git.auth_type` supports `none`, `ssh_command`, and `https_token` (token read from `git.https_token_env`).
- For `https_token` auth, you can set token either in `git.https_token` (inline) or via env var named by `git.https_token_env`.
- `extras.commands` runs shell commands in an isolated temp directory and captures produced files.
- Captured extras are written into archive/git under `extras.folder/<backup.name>/...`.
