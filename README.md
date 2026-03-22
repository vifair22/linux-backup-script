# linux-backup

Root-aware backup utility for Linux systems.

## Features

- TOML config with recursive include directories and absolute include files
- Subtractive excludes for files and directory subtrees
- `tar.lz4` archives with preserved metadata and root-relative path mapping
- Configurable backup backend: built-in `tar` or external `c-backup`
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
linux-backup validate-config
linux-backup list-scope
linux-backup list-scope --scope archive
linux-backup list-scope --scope git
linux-backup list-scope --scope both
sudo linux-backup run --dry-run
sudo linux-backup run --dry-run --dry-run-precise
sudo linux-backup run
sudo linux-backup run --backend c-backup
sudo linux-backup install-sbin
sudo linux-backup uninstall-sbin
sudo linux-backup install-bash-completion
sudo linux-backup uninstall-bash-completion
sudo linux-backup install-systemd
sudo linux-backup uninstall-systemd
```

By default the CLI reads config from `/etc/linux-backup/config.toml`.
Use `--config /path/to/config.toml` to override.
If the config file does not exist, the CLI creates a template file automatically and exits.
`list-scope` defaults to grouped output (`both`, `archive-only`, `git-only`).

To make `sudo linux-backup ...` work without full paths, run:

```bash
sudo linux-backup install-sbin
sudo linux-backup uninstall-sbin
```

This installs a wrapper at `/usr/local/sbin/linux-backup` pointing to your current executable.

## Bash completion

Install or remove a system-level bash completion file:

```bash
sudo linux-backup install-bash-completion
sudo linux-backup uninstall-bash-completion
```

Default install path is `/etc/bash_completion.d/linux-backup`.

After install, open a new shell session (or source your bash completion setup) to activate completions.

## Systemd templates

Install and manage systemd integration directly from the CLI:

```bash
sudo linux-backup install-systemd
sudo linux-backup uninstall-systemd
```

`install-systemd` prompts for schedule:

- Daily -> time of day (`HH:MM`)
- Weekly -> weekday (`1-7`) then time of day (`HH:MM`)
- Custom -> raw `OnCalendar` string

It also prompts whether to enable `WakeSystem=true` so the timer can wake the system for backups.

It auto-detects the current Python/venv path and writes:

- `/etc/systemd/system/linux-backup.service`
- `/etc/systemd/system/linux-backup.timer`

The generated service uses `systemd-inhibit` (when available) to block sleep while a backup is running, and falls back to running normally if inhibition is temporarily unavailable.

- Timer schedule: daily at `03:00` (`OnCalendar=*-*-* 03:00:00`)
- Missed runs: enabled (`Persistent=true`), so a missed run triggers once on next boot/start
- No multi-catchup flood: systemd does not run one job per missed day for this timer

Optional non-interactive install:

```bash
sudo linux-backup install-systemd --on-calendar "*-*-* 03:00:00"
sudo linux-backup install-systemd --on-calendar "*-*-* 03:00:00" --wake-system --no-prompt-wake
```

## Config notes

- All include/exclude paths must be absolute.
- Include directories are recursive and include hidden files.
- Excludes are subtractive: excluded paths are removed from the resolved include set.
- Archive filenames follow: `YYYYMMDDTHHMMSS-name.tar.lz4`.
- `backup.destination_dir` is the top-level linux-backup state directory.
- `backup.tar_dir` defaults to `<backup.destination_dir>/tars`.
- `backup.backend` defaults to `tar`; set `backup.backend = "c-backup"` to delegate backup storage to c-backup.
- When `backup.backend = "c-backup"`, linux-backup manages c-backup repo lifecycle (init if needed), syncs policy from config, and runs `backup run`.
- `c_backup.repo_path` defaults to `<backup.destination_dir>/c-backup`.
- `run --backend ...` overrides the configured backend for a single invocation.
- Retention cleanup runs only after successful backup steps.
- Git snapshot mode includes only git-diffable files and skips files larger than `max_file_size_bytes`.
- `git.repo_url` is optional; if empty, git snapshots are kept in the local snapshot repo without pushing.
- `git.repo_local_path` defaults to `<backup.destination_dir>/repo_local_path`.
- `git.committer_name` and `git.committer_email` are applied to the local snapshot repo on every run.
- If `git.repo_url` is set, the tool enforces `git.remote_name` URL each run and pushes with upstream tracking.
- `git_include`/`git_exclude` are explicit; if `git_include` resolves empty, git snapshot is skipped.
- `git.auth_type` supports `none`, `ssh_command`, and `https_token` (token read from `git.https_token_env`).
- For `https_token` auth, you can set token either in `git.https_token` (inline) or via env var named by `git.https_token_env`.
- Git text/binary filtering uses a fast Git-compatible heuristic (NUL-byte check in first 8000 bytes).
- Snapshot copy is incremental: unchanged files are not recopied between runs.
- Scope resolution uses on-disk directory metadata cache between runs to avoid full rescans of unchanged trees.
- Archive creation streams resolved paths directly (no full in-memory archive path materialization).
- `extras.commands` runs shell commands in an isolated temp directory and captures produced files.
- `extras.folder` is an absolute export root and defaults to `<backup.destination_dir>/extras/export`.
- `extras.work_dir` defaults to `<backup.destination_dir>/extras/work`.
- Captured extras are exported to `<extras.folder>/<backup.name>/...` and automatically injected into tar, git, and c-backup runs.
