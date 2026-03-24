from __future__ import annotations

import argparse
import itertools
import logging
import os
import pwd
import shlex
import shutil
import stat
import sys
import time
from datetime import datetime
from pathlib import Path

from backup_tool.archive import ArchiveEntry, create_tar_lz4
from backup_tool.c_backup_backend import run_c_backup
from backup_tool.config import BackupConfig, IncludeExclude, load_config
from backup_tool.extras import run_extras_commands
from backup_tool.git_snapshot import estimate_git_snapshot, run_git_snapshot
from backup_tool.lock import run_lock
from backup_tool.logging_utils import configure_logging
from backup_tool.resolver import iter_resolved_paths, resolve_paths, resolve_scope
from backup_tool.retention import prune_backups, select_backups_for_deletion
from backup_tool.systemd_integration import (
    install_systemd_integration,
    prompt_on_calendar,
    prompt_wake_system,
    resolve_cli_executable,
    uninstall_systemd_integration,
)


LOGGER = logging.getLogger("linux-backup")
DEFAULT_CONFIG_PATH = Path("/etc/linux-backup/config.toml")
CONFIG_TEMPLATE = """# linux-backup configuration template

[include]
dirs = [
  "/etc",
]
files = []

[exclude]
dirs = [
  "/etc/ssl",
]
files = []

# Explicit scope for git text snapshots.
# If empty, git snapshot step is skipped.
[git_include]
dirs = [
  "/etc",
]
files = []

[git_exclude]
dirs = [
  "/etc/ssl",
]
files = []

[extras]
enabled = true
folder = "/var/backups/linux/extras/export"
commands = [
  "emerge --info > emerge-info.txt",
  "qlist -Iv > installed-packages.txt",
]
# Optional; defaults to <backup.destination_dir>/extras/work
# work_dir = "/var/backups/linux/extras/work"

[backup]
destination_dir = "/var/backups/linux"
tar_dir = "/var/backups/linux/tars"
name = "workstation"
retain_count = 14
backend = "tar"

[c_backup]
binary = "backup"
# Optional; defaults to <backup.destination_dir>/c-backup
# repo_path = "/var/backups/linux/c-backup"

# Optional policy controls; omit to keep c-backup defaults.
# keep_snaps = 14
# keep_daily = 0
# keep_weekly = 0
# keep_monthly = 0
# keep_yearly = 0
# auto_pack = true
# auto_gc = true
# auto_prune = true
# verify_after = false
# strict_meta = false

[git]
enabled = false
repo_url = ""
remote_name = "origin"
branch = "main"
max_file_size_bytes = 5242880

committer_name = "linux-backup"
committer_email = "linux-backup@localhost"

auth_type = "none"
ssh_command = ""
https_username = "x-access-token"
https_token_env = "GIT_BACKUP_TOKEN"
https_token = ""

# Optional; defaults to <backup.destination_dir>/repo_local_path
# repo_local_path = "/var/backups/linux/repo_local_path"
"""


def _format_bytes(value: int) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    size = float(value)
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{int(value)} B"


def _format_timing_rollup(total_duration: float, phase_durations: list[tuple[str, float]]) -> str:
    name_width = max(len(name) for name, _ in phase_durations)
    lines = [f"Timing Rollup: total={total_duration:.2f}s"]
    for name, duration in phase_durations:
        pct = (duration / total_duration * 100.0) if total_duration > 0 else 0.0
        lines.append(f"  {name.ljust(name_width)}  {duration:6.2f}s  ({pct:5.1f}%)")
    return "\n".join(lines)


def _directory_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _, files in os.walk(path):
        root_path = Path(root)
        for file_name in files:
            file_path = root_path / file_name
            try:
                total += file_path.stat().st_size
            except OSError:
                continue
    return total


def _archives_size_bytes(destination: Path, backup_name: str) -> int:
    total = 0
    pattern = f"*-{backup_name}.tar.lz4"
    for archive in destination.glob(pattern):
        try:
            total += archive.stat().st_size
        except OSError:
            continue
    return total


def _require_root() -> None:
    if os.environ.get("BACKUP_TOOL_ALLOW_NON_ROOT") == "1":
        return
    if os.geteuid() != 0:
        raise PermissionError("This utility must run as root")


def _load_and_validate(config_path: Path) -> BackupConfig:
    if not config_path.exists():
        _create_template_config(config_path)
        raise FileNotFoundError(
            "Config file not found. Created template config at "
            f"{config_path}. Edit it and rerun."
        )
    _warn_if_insecure_config(config_path)
    return load_config(config_path)


def _create_template_config(config_path: Path) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(CONFIG_TEMPLATE, encoding="utf-8")
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        pass


def _warn_if_insecure_config(config_path: Path) -> None:
    st = config_path.stat()
    expected_uid = os.geteuid()
    mode_bits = stat.S_IMODE(st.st_mode)
    issues: list[str] = []

    if st.st_uid != expected_uid:
        issues.append(f"owner uid is {st.st_uid}, expected {expected_uid}")
    if mode_bits != 0o600:
        issues.append(f"permissions are {mode_bits:04o}, expected 0600")

    if not issues:
        return

    try:
        expected_user = pwd.getpwuid(expected_uid).pw_name
    except KeyError:
        expected_user = str(expected_uid)

    LOGGER.warning("@" * 59)
    LOGGER.warning("@ WARNING: INSECURE BACKUP CONFIG PERMISSIONS DETECTED! @")
    LOGGER.warning("@" * 59)
    LOGGER.warning("Config file: %s", config_path)
    for issue in issues:
        LOGGER.warning(" - %s", issue)
    LOGGER.warning("Secrets in this file may be viewed by other users!")
    LOGGER.warning("Recommended fix: chown %s '%s' && chmod 600 '%s'", expected_user, config_path, config_path)


def cmd_edit_config(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    if not config_path.exists():
        _create_template_config(config_path)
        print(f"Created template config at {config_path}")
    editor = os.environ.get("EDITOR") or os.environ.get("VISUAL") or "nano"
    os.execvp(editor, [editor, str(config_path)])
    return 0  # unreachable


def cmd_validate_config(args: argparse.Namespace) -> int:
    _load_and_validate(Path(args.config))
    print("Config is valid")
    return 0


def cmd_list_scope(args: argparse.Namespace) -> int:
    config = _load_and_validate(Path(args.config))
    archive_scope = resolve_scope(config)
    git_scope = resolve_paths(config.git_include, config.git_exclude)

    archive_set = set(archive_scope.paths)
    git_set = set(git_scope.paths)

    both = tuple(sorted(archive_set & git_set, key=lambda item: str(item)))
    archive_only = tuple(sorted(archive_set - git_set, key=lambda item: str(item)))
    git_only = tuple(sorted(git_set - archive_set, key=lambda item: str(item)))

    if args.scope == "archive":
        for item in tuple(sorted(archive_set, key=lambda item: str(item))):
            print(item)
        return 0

    if args.scope == "git":
        for item in tuple(sorted(git_set, key=lambda item: str(item))):
            print(item)
        return 0

    if args.scope == "both":
        for item in both:
            print(item)
        return 0

    print(f"[both] count={len(both)}")
    for item in both:
        print(item)
    print(f"[archive-only] count={len(archive_only)}")
    for item in archive_only:
        print(item)
    print(f"[git-only] count={len(git_only)}")
    for item in git_only:
        print(item)
    return 0


def cmd_install_systemd(args: argparse.Namespace) -> int:
    _require_root()
    if args.wake_system and args.no_wake_system:
        raise ValueError("Use only one of --wake-system or --no-wake-system")
    config_path = Path(args.config)
    if not config_path.exists():
        _create_template_config(config_path)
        print(f"Created template config at {config_path}")

    on_calendar = args.on_calendar or prompt_on_calendar()
    wake_system = args.wake_system
    if not args.no_prompt_wake and not args.wake_system and not args.no_wake_system:
        wake_system = prompt_wake_system()
    if args.no_wake_system:
        wake_system = False

    service_path, timer_path = install_systemd_integration(config_path, on_calendar, wake_system)
    print(f"Installed service: {service_path}")
    print(f"Installed timer: {timer_path}")
    print(f"Schedule: {on_calendar}")
    print(f"WakeSystem: {'enabled' if wake_system else 'disabled'}")
    print("Timer enabled and started")
    return 0


def cmd_uninstall_systemd(args: argparse.Namespace) -> int:
    _require_root()
    service_path, timer_path = uninstall_systemd_integration()
    print(f"Removed service: {service_path}")
    print(f"Removed timer: {timer_path}")
    return 0


def cmd_install_sbin(args: argparse.Namespace) -> int:
    _require_root()
    target = Path(args.target)
    if not target.is_absolute():
        raise ValueError("--target must be an absolute path")

    cli_exec = resolve_cli_executable()
    if cli_exec is not None:
        exec_line = f"exec {shlex.quote(str(cli_exec))} \"$@\""
    else:
        python_exec = Path(sys.executable).resolve()
        exec_line = f"exec {shlex.quote(str(python_exec))} -m backup_tool.cli \"$@\""

    wrapper = "#!/bin/sh\n" + exec_line + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(wrapper, encoding="utf-8")
    target.chmod(0o755)
    print(f"Installed sudo wrapper: {target}")
    print("You can now run: sudo linux-backup run")
    return 0


def cmd_uninstall_sbin(args: argparse.Namespace) -> int:
    _require_root()
    target = Path(args.target)
    if not target.is_absolute():
        raise ValueError("--target must be an absolute path")

    if not target.exists():
        print(f"No wrapper found at: {target}")
        return 0

    if target.is_dir():
        raise ValueError(f"Refusing to remove directory target: {target}")

    target.unlink()
    print(f"Removed sudo wrapper: {target}")
    return 0


def _render_bash_completion(program_name: str) -> str:
    try:
        import argcomplete  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("Bash completion support requires argcomplete to be installed") from exc

    try:
        return argcomplete.shellcode([program_name], shell="bash")
    except TypeError:
        return argcomplete.shellcode(program_name, shell="bash")


def cmd_install_bash_completion(args: argparse.Namespace) -> int:
    _require_root()
    target = Path(args.target)
    if not target.is_absolute():
        raise ValueError("--target must be an absolute path")

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_render_bash_completion("linux-backup"), encoding="utf-8")
    target.chmod(0o644)
    print(f"Installed bash completion: {target}")
    print("Open a new shell or source your bash completion files to activate")
    return 0


def cmd_uninstall_bash_completion(args: argparse.Namespace) -> int:
    _require_root()
    target = Path(args.target)
    if not target.is_absolute():
        raise ValueError("--target must be an absolute path")

    if not target.exists():
        print(f"No bash completion file found at: {target}")
        return 0

    if target.is_dir():
        raise ValueError(f"Refusing to remove directory target: {target}")

    target.unlink()
    print(f"Removed bash completion: {target}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    _require_root()
    if args.dry_run_precise and not args.dry_run:
        raise ValueError("--dry-run-precise can only be used with --dry-run")
    config = _load_and_validate(Path(args.config))
    backend = args.backend or config.backup.backend

    destination = config.backup.destination_dir
    tar_dir = config.backup.tar_dir
    archive_scope_cache = destination / f".scope-cache-{config.backup.name}-archive.json"
    git_scope_cache = destination / f".scope-cache-{config.backup.name}-git.json"
    if args.dry_run:
        if backend == "tar":
            scope = resolve_scope(config)
            if not scope.paths:
                raise RuntimeError("Nothing to back up after exclude rules were applied")

            timestamp = datetime.now().strftime("%Y%m%dT%H%M%S")
            archive_name = f"{timestamp}-{config.backup.name}.tar.lz4"
            final_archive_path = tar_dir / archive_name
            existing_for_deletion = []
            if tar_dir.exists():
                existing_for_deletion = select_backups_for_deletion(
                    tar_dir,
                    config.backup.name,
                    config.backup.retain_count,
                )

            print(f"DRY RUN: backend=tar")
            print(f"DRY RUN: would create archive {final_archive_path}")
            print(f"DRY RUN: resolved {len(scope.paths)} filesystem objects")
            print(f"DRY RUN: retention would delete {len(existing_for_deletion)} archive(s)")
            for archive in existing_for_deletion:
                print(f"DRY RUN: would delete {archive}")
        else:
            binary_value = config.c_backup.binary
            if "/" in binary_value:
                resolved_binary = Path(binary_value)
            else:
                resolved_binary_raw = shutil.which(binary_value)
                resolved_binary = Path(resolved_binary_raw) if resolved_binary_raw else None

            print("DRY RUN: backend=c-backup")
            print(f"DRY RUN: would ensure c-backup repo exists at {config.c_backup.repo_path}")
            include_count = len(config.include.dirs) + len(config.include.files)
            if config.extras.enabled:
                include_count += 1
            print(
                "DRY RUN: would sync c-backup policy from config "
                f"(include={include_count} "
                f"exclude={len(config.exclude.dirs) + len(config.exclude.files)})"
            )
            print(f"DRY RUN: would run c-backup backup in repo {config.c_backup.repo_path}")
            if resolved_binary is not None:
                print(f"DRY RUN: c-backup binary resolved to {resolved_binary}")
            else:
                print(f"DRY RUN: c-backup binary not found in PATH: {binary_value}")

        if config.git.enabled:
            git_scope = resolve_paths(config.git_include, config.git_exclude)
            print(f"DRY RUN: git scope resolved {len(git_scope.paths)} filesystem objects")
            if not git_scope.paths:
                print(
                    "DRY RUN: git snapshot skipped (git_include resolved empty; "
                    "explicit git scope is required)"
                )
            else:
                quick_considered = 0
                quick_size_ok = 0
                quick_size_ok_bytes = 0
                for path in git_scope.paths:
                    if not path.exists():
                        continue
                    try:
                        st = os.lstat(path)
                    except OSError as exc:
                        LOGGER.warning("Skipping file in dry-run git estimate due to stat error: %s (%s)", path, exc)
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    quick_considered += 1
                    if st.st_size <= config.git.max_file_size_bytes:
                        quick_size_ok += 1
                        quick_size_ok_bytes += st.st_size
                print(
                    "DRY RUN: git snapshot quick estimate considered="
                    f"{quick_considered} size_ok={quick_size_ok} "
                    f"skipped_large={quick_considered - quick_size_ok}"
                )
                print(
                    "DRY RUN: git folder size estimate (upper bound before binary filter/compression) "
                    f"~ {_format_bytes(quick_size_ok_bytes)}"
                )
                repo_path = config.git.repo_local_path
                if repo_path.exists():
                    current_repo_bytes = 0
                    for root, _, files in os.walk(repo_path):
                        root_path = Path(root)
                        if root_path == repo_path / ".git" or (repo_path / ".git") in root_path.parents:
                            continue
                        for file_name in files:
                            file_path = root_path / file_name
                            try:
                                current_repo_bytes += file_path.stat().st_size
                            except OSError:
                                continue
                    print(
                        "DRY RUN: current git working tree size "
                        f"~ {_format_bytes(current_repo_bytes)} at {repo_path}"
                    )
                print(
                    "DRY RUN: binary/diffable detection is skipped for speed; "
                    "real run will apply git diffability checks"
                )
                if args.dry_run_precise:
                    precise = estimate_git_snapshot(git_scope.paths, config.git.max_file_size_bytes)
                    print(
                        "DRY RUN: precise git estimate considered="
                        f"{precise.considered_files} included={precise.included_files} "
                        f"skipped_large={precise.skipped_large_files} "
                        f"skipped_binary={precise.skipped_binary_files}"
                    )
                    print(
                        "DRY RUN: precise post-filter git content size "
                        f"~ {_format_bytes(precise.included_bytes)}"
                    )
        if config.extras.enabled:
            print(
                "DRY RUN: extras enabled with "
                f"{len(config.extras.commands)} command(s), output folder '{config.extras.folder / config.backup.name}'"
            )
        return 0

    destination.mkdir(parents=True, exist_ok=True)
    tar_dir.mkdir(parents=True, exist_ok=True)
    run_start = time.perf_counter()

    with run_lock(destination / f".{config.backup.name}.lock"):
        timestamp = datetime.now().strftime("%Y%m%dT%H%M%S")

        if backend == "tar":
            resolve_duration = 0.0
            extras_duration = 0.0
            archive_duration = 0.0
            git_duration = 0.0
            retention_duration = 0.0

            t0 = time.perf_counter()
            archive_paths_iter = iter_resolved_paths(config.include, config.exclude, cache_file=archive_scope_cache)
            try:
                first_archive_path = next(archive_paths_iter)
            except StopIteration:
                raise RuntimeError("Nothing to back up after exclude rules were applied")
            archive_paths_for_archive = itertools.chain((first_archive_path,), archive_paths_iter)

            git_scope = resolve_paths(config.git_include, config.git_exclude, cache_file=git_scope_cache) if config.git.enabled else None
            t1 = time.perf_counter()
            resolve_duration = t1 - t0
            LOGGER.info("Phase timing: resolve_scope %.2fs", resolve_duration)

            archive_name = f"{timestamp}-{config.backup.name}.tar.lz4"
            temp_archive_path = tar_dir / f".{archive_name}.tmp"
            final_archive_path = tar_dir / archive_name

            t2_start = time.perf_counter()
            extras_result = run_extras_commands(
                extras_settings=config.extras,
                backup_name=config.backup.name,
            )
            t2_end = time.perf_counter()
            if config.extras.enabled:
                extras_duration = t2_end - t2_start
                LOGGER.info("Phase timing: extras %.2fs", extras_duration)
            extra_entries = tuple(
                ArchiveEntry(source_path=source, arcname=str(target_rel))
                for source, target_rel in extras_result.file_map.items()
            )

            LOGGER.info("Creating archive %s", final_archive_path)
            try:
                t3_start = time.perf_counter()
                archive_result = create_tar_lz4(archive_paths_for_archive, temp_archive_path, extra_entries=extra_entries)
                temp_archive_path.replace(final_archive_path)
                t3_end = time.perf_counter()
                archive_duration = t3_end - t3_start
                LOGGER.info("Phase timing: archive %.2fs", archive_duration)

                t4_start = time.perf_counter()
                if config.git.enabled and git_scope is not None and not git_scope.paths:
                    LOGGER.info("Git snapshot skipped: git_include resolved empty (explicit git scope required)")
                    git_result = None
                else:
                    git_result = run_git_snapshot(
                        git_settings=config.git,
                        candidate_paths=git_scope.paths if git_scope is not None else (),
                        timestamp=timestamp,
                        backup_name=config.backup.name,
                        default_repo_path_parent=destination,
                        extra_files=extras_result.file_map,
                    )
                t4_end = time.perf_counter()
                if config.git.enabled:
                    git_duration = t4_end - t4_start
                    LOGGER.info("Phase timing: git_snapshot %.2fs", git_duration)

                t5_start = time.perf_counter()
                deleted = prune_backups(
                    destination_dir=tar_dir,
                    backup_name=config.backup.name,
                    retain_count=config.backup.retain_count,
                )
                t5_end = time.perf_counter()
                retention_duration = t5_end - t5_start
                LOGGER.info("Phase timing: retention %.2fs", retention_duration)
            except Exception:
                if temp_archive_path.exists():
                    temp_archive_path.unlink()
                raise

            LOGGER.info(
                "Archive complete: archived=%d skipped_socket=%d skipped_fifo=%d skipped_error=%d",
                archive_result.archived_count,
                archive_result.skipped_socket_count,
                archive_result.skipped_fifo_count,
                archive_result.skipped_error_count,
            )
            if config.extras.enabled:
                LOGGER.info(
                    "Extras captured: commands=%d files=%d export_dir=%s",
                    extras_result.command_count,
                    len(extras_result.file_map),
                    extras_result.persisted_dir,
                )
            if config.git.enabled and git_result is not None:
                LOGGER.info(
                    "Git snapshot: considered=%d included=%d skipped_large=%d skipped_binary=%d committed=%s pushed=%s",
                    git_result.considered_files,
                    git_result.included_files,
                    git_result.skipped_large_files,
                    git_result.skipped_binary_files,
                    git_result.committed,
                    git_result.pushed,
                )
            LOGGER.info("Retention cleanup removed %d archive(s)", len(deleted))
            total_duration = time.perf_counter() - run_start
            phase_durations = [
                ("resolve", resolve_duration),
                ("extras", extras_duration),
                ("archive", archive_duration),
                ("git", git_duration),
                ("retention", retention_duration),
            ]
            LOGGER.info(_format_timing_rollup(total_duration, phase_durations))

            archives_total_bytes = _archives_size_bytes(tar_dir, config.backup.name)
            LOGGER.info(
                "Storage summary: archives=%s in %s",
                _format_bytes(archives_total_bytes),
                tar_dir,
            )
            if config.git.enabled:
                repo_path = config.git.repo_local_path
                git_repo_total_bytes = _directory_size_bytes(repo_path)
                LOGGER.info(
                    "Storage summary: git_repo=%s at %s",
                    _format_bytes(git_repo_total_bytes),
                    repo_path,
                )

            print(final_archive_path)
        else:
            resolve_duration = 0.0
            extras_duration = 0.0
            c_backup_duration = 0.0
            git_duration = 0.0

            t0 = time.perf_counter()
            git_scope = resolve_paths(config.git_include, config.git_exclude, cache_file=git_scope_cache) if config.git.enabled else None
            t1 = time.perf_counter()
            resolve_duration = t1 - t0
            LOGGER.info("Phase timing: resolve_scope %.2fs", resolve_duration)

            t2_start = time.perf_counter()
            extras_result = run_extras_commands(
                extras_settings=config.extras,
                backup_name=config.backup.name,
            )
            t2_end = time.perf_counter()
            if config.extras.enabled:
                extras_duration = t2_end - t2_start
                LOGGER.info("Phase timing: extras %.2fs", extras_duration)

            c_backup_include_dirs = config.include.dirs
            if extras_result.persisted_dir is not None:
                c_backup_include_dirs = c_backup_include_dirs + (extras_result.persisted_dir,)
            c_backup_include = IncludeExclude(dirs=c_backup_include_dirs, files=config.include.files)

            t3_start = time.perf_counter()
            c_backup_result = run_c_backup(
                settings=config.c_backup,
                include=c_backup_include,
                exclude=config.exclude,
            )
            t3_end = time.perf_counter()
            c_backup_duration = t3_end - t3_start
            LOGGER.info("Phase timing: c-backup %.2fs", c_backup_duration)
            LOGGER.info(
                "c-backup run complete: repo=%s initialized_repo=%s",
                c_backup_result.repo_path,
                c_backup_result.initialized_repo,
            )
            if config.extras.enabled:
                LOGGER.info(
                    "Extras captured: commands=%d files=%d persisted_dir=%s",
                    extras_result.command_count,
                    len(extras_result.file_map),
                    extras_result.persisted_dir,
                )

            t4_start = time.perf_counter()
            if config.git.enabled and git_scope is not None and not git_scope.paths:
                LOGGER.info("Git snapshot skipped: git_include resolved empty (explicit git scope required)")
                git_result = None
            else:
                git_result = run_git_snapshot(
                    git_settings=config.git,
                    candidate_paths=git_scope.paths if git_scope is not None else (),
                    timestamp=timestamp,
                    backup_name=config.backup.name,
                    default_repo_path_parent=destination,
                    extra_files=extras_result.file_map,
                )
            t4_end = time.perf_counter()
            if config.git.enabled:
                git_duration = t4_end - t4_start
                LOGGER.info("Phase timing: git_snapshot %.2fs", git_duration)
            if config.git.enabled and git_result is not None:
                LOGGER.info(
                    "Git snapshot: considered=%d included=%d skipped_large=%d skipped_binary=%d committed=%s pushed=%s",
                    git_result.considered_files,
                    git_result.included_files,
                    git_result.skipped_large_files,
                    git_result.skipped_binary_files,
                    git_result.committed,
                    git_result.pushed,
                )

            total_duration = time.perf_counter() - run_start
            phase_durations = [
                ("resolve", resolve_duration),
                ("extras", extras_duration),
                ("c-backup", c_backup_duration),
                ("git", git_duration),
            ]
            LOGGER.info(_format_timing_rollup(total_duration, phase_durations))

            c_backup_repo_total_bytes = _directory_size_bytes(c_backup_result.repo_path)
            LOGGER.info(
                "Storage summary: c_backup_repo=%s at %s",
                _format_bytes(c_backup_repo_total_bytes),
                c_backup_result.repo_path,
            )
            if config.git.enabled:
                repo_path = config.git.repo_local_path
                git_repo_total_bytes = _directory_size_bytes(repo_path)
                LOGGER.info(
                    "Storage summary: git_repo=%s at %s",
                    _format_bytes(git_repo_total_bytes),
                    repo_path,
                )

            print(c_backup_result.repo_path)

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Linux backup utility")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="Run backup")
    run_parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"Path to TOML config (default: {DEFAULT_CONFIG_PATH})",
    )
    run_parser.add_argument("--dry-run", action="store_true", help="Preview backup actions without writing")
    run_parser.add_argument(
        "--dry-run-precise",
        action="store_true",
        help="With --dry-run, perform full text/binary filtering for accurate git size estimate",
    )
    run_parser.add_argument(
        "--backend",
        choices=["tar", "c-backup"],
        help="Override configured backup backend for this run",
    )
    run_parser.set_defaults(func=cmd_run)

    edit_config_parser = subparsers.add_parser("edit-config", help="Open config in $EDITOR")
    edit_config_parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"Path to TOML config (default: {DEFAULT_CONFIG_PATH})",
    )
    edit_config_parser.set_defaults(func=cmd_edit_config)

    validate_parser = subparsers.add_parser("validate-config", help="Validate config")
    validate_parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"Path to TOML config (default: {DEFAULT_CONFIG_PATH})",
    )
    validate_parser.set_defaults(func=cmd_validate_config)

    list_parser = subparsers.add_parser("list-scope", help="List resolved backup scope")
    list_parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"Path to TOML config (default: {DEFAULT_CONFIG_PATH})",
    )
    list_parser.add_argument(
        "--scope",
        choices=["all", "archive", "git", "both"],
        default="all",
        help="Filter listed paths by scope (default: all grouped)",
    )
    list_parser.set_defaults(func=cmd_list_scope)

    install_systemd_parser = subparsers.add_parser("install-systemd", help="Install and enable systemd timer")
    install_systemd_parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"Path to TOML config used by service (default: {DEFAULT_CONFIG_PATH})",
    )
    install_systemd_parser.add_argument(
        "--on-calendar",
        help="Optional raw systemd OnCalendar value (if omitted, interactive prompt is used)",
    )
    install_systemd_parser.add_argument(
        "--wake-system",
        action="store_true",
        help="Set WakeSystem=true in timer",
    )
    install_systemd_parser.add_argument(
        "--no-wake-system",
        action="store_true",
        help="Set WakeSystem=false in timer",
    )
    install_systemd_parser.add_argument(
        "--no-prompt-wake",
        action="store_true",
        help="Do not ask interactively about WakeSystem (default false unless --wake-system)",
    )
    install_systemd_parser.set_defaults(func=cmd_install_systemd)

    uninstall_systemd_parser = subparsers.add_parser("uninstall-systemd", help="Disable and remove systemd timer/service")
    uninstall_systemd_parser.set_defaults(func=cmd_uninstall_systemd)

    install_sbin_parser = subparsers.add_parser("install-sbin", help="Install sudo-friendly wrapper in /usr/local/sbin")
    install_sbin_parser.add_argument(
        "--target",
        default="/usr/local/sbin/linux-backup",
        help="Absolute wrapper path (default: /usr/local/sbin/linux-backup)",
    )
    install_sbin_parser.set_defaults(func=cmd_install_sbin)

    uninstall_sbin_parser = subparsers.add_parser("uninstall-sbin", help="Remove sudo-friendly wrapper from /usr/local/sbin")
    uninstall_sbin_parser.add_argument(
        "--target",
        default="/usr/local/sbin/linux-backup",
        help="Absolute wrapper path (default: /usr/local/sbin/linux-backup)",
    )
    uninstall_sbin_parser.set_defaults(func=cmd_uninstall_sbin)

    install_completion_parser = subparsers.add_parser(
        "install-bash-completion",
        help="Install bash completion script",
    )
    install_completion_parser.add_argument(
        "--target",
        default="/etc/bash_completion.d/linux-backup",
        help="Absolute completion path (default: /etc/bash_completion.d/linux-backup)",
    )
    install_completion_parser.set_defaults(func=cmd_install_bash_completion)

    uninstall_completion_parser = subparsers.add_parser(
        "uninstall-bash-completion",
        help="Remove bash completion script",
    )
    uninstall_completion_parser.add_argument(
        "--target",
        default="/etc/bash_completion.d/linux-backup",
        help="Absolute completion path (default: /etc/bash_completion.d/linux-backup)",
    )
    uninstall_completion_parser.set_defaults(func=cmd_uninstall_bash_completion)

    return parser


def main() -> int:
    parser = build_parser()
    try:
        import argcomplete  # type: ignore[import-not-found]
    except ImportError:
        argcomplete = None

    if argcomplete is not None:
        argcomplete.autocomplete(parser)
    args = parser.parse_args()
    configure_logging(args.verbose)
    try:
        return args.func(args)
    except Exception as exc:
        LOGGER.error("Backup failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
