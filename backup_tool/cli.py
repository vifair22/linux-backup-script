from __future__ import annotations

import argparse
import logging
import os
import pwd
import stat
from datetime import datetime
from pathlib import Path

from backup_tool.archive import ArchiveEntry, create_tar_lz4
from backup_tool.config import BackupConfig, load_config
from backup_tool.extras import run_extras_commands
from backup_tool.git_snapshot import analyze_git_candidates, run_git_snapshot
from backup_tool.lock import run_lock
from backup_tool.logging_utils import configure_logging
from backup_tool.resolver import resolve_scope
from backup_tool.retention import prune_backups, select_backups_for_deletion


LOGGER = logging.getLogger("linux-backup")


def _require_root() -> None:
    if os.environ.get("BACKUP_TOOL_ALLOW_NON_ROOT") == "1":
        return
    if os.geteuid() != 0:
        raise PermissionError("This utility must run as root")


def _load_and_validate(config_path: Path) -> BackupConfig:
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    _warn_if_insecure_config(config_path)
    return load_config(config_path)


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


def cmd_validate_config(args: argparse.Namespace) -> int:
    _load_and_validate(Path(args.config))
    print("Config is valid")
    return 0


def cmd_list_scope(args: argparse.Namespace) -> int:
    config = _load_and_validate(Path(args.config))
    scope = resolve_scope(config)
    for item in scope.paths:
        print(item)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    _require_root()
    config = _load_and_validate(Path(args.config))

    destination = config.backup.destination_dir
    if args.dry_run:
        scope = resolve_scope(config)
        if not scope.paths:
            raise RuntimeError("Nothing to back up after exclude rules were applied")

        timestamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        archive_name = f"{timestamp}-{config.backup.name}.tar.lz4"
        final_archive_path = destination / archive_name
        existing_for_deletion = []
        if destination.exists():
            existing_for_deletion = select_backups_for_deletion(
                destination,
                config.backup.name,
                config.backup.retain_count,
            )

        print(f"DRY RUN: would create archive {final_archive_path}")
        print(f"DRY RUN: resolved {len(scope.paths)} filesystem objects")
        print(f"DRY RUN: retention would delete {len(existing_for_deletion)} archive(s)")
        for archive in existing_for_deletion:
            print(f"DRY RUN: would delete {archive}")

        if config.git.enabled:
            git_plan = analyze_git_candidates(scope.paths, config.git.max_file_size_bytes)
            print(
                "DRY RUN: git snapshot considered="
                f"{git_plan.considered_files} included={git_plan.included_files} "
                f"skipped_large={git_plan.skipped_large_files} "
                f"skipped_binary={git_plan.skipped_binary_files}"
            )
        if config.extras.enabled:
            print(
                "DRY RUN: extras enabled with "
                f"{len(config.extras.commands)} command(s), output folder '{config.extras.folder}/{config.backup.name}'"
            )
        return 0

    destination.mkdir(parents=True, exist_ok=True)

    with run_lock(destination / f".{config.backup.name}.lock"):
        scope = resolve_scope(config)
        if not scope.paths:
            raise RuntimeError("Nothing to back up after exclude rules were applied")

        timestamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        archive_name = f"{timestamp}-{config.backup.name}.tar.lz4"
        temp_archive_path = destination / f".{archive_name}.tmp"
        final_archive_path = destination / archive_name

        extras_result = run_extras_commands(
            extras_settings=config.extras,
            backup_name=config.backup.name,
            destination_dir=destination,
        )
        extra_entries = tuple(
            ArchiveEntry(source_path=source, arcname=str(target_rel))
            for source, target_rel in extras_result.file_map.items()
        )

        LOGGER.info("Creating archive %s", final_archive_path)
        try:
            archive_result = create_tar_lz4(scope.paths, temp_archive_path, extra_entries=extra_entries)
            temp_archive_path.replace(final_archive_path)

            git_result = run_git_snapshot(
                git_settings=config.git,
                candidate_paths=scope.paths,
                timestamp=timestamp,
                backup_name=config.backup.name,
                default_repo_path_parent=destination,
                extra_files=extras_result.file_map,
            )

            deleted = prune_backups(
                destination_dir=destination,
                backup_name=config.backup.name,
                retain_count=config.backup.retain_count,
            )
        except Exception:
            if temp_archive_path.exists():
                temp_archive_path.unlink()
            raise

        LOGGER.info(
            "Archive complete: archived=%d skipped_socket=%d skipped_fifo=%d",
            archive_result.archived_count,
            archive_result.skipped_socket_count,
            archive_result.skipped_fifo_count,
        )
        if config.extras.enabled:
            LOGGER.info(
                "Extras captured: commands=%d files=%d folder=%s/%s",
                extras_result.command_count,
                len(extras_result.file_map),
                config.extras.folder,
                config.backup.name,
            )
        if config.git.enabled:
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

    print(final_archive_path)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Linux backup utility")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="Run backup")
    run_parser.add_argument("--config", required=True, help="Path to TOML config")
    run_parser.add_argument("--dry-run", action="store_true", help="Preview backup actions without writing")
    run_parser.set_defaults(func=cmd_run)

    validate_parser = subparsers.add_parser("validate-config", help="Validate config")
    validate_parser.add_argument("--config", required=True, help="Path to TOML config")
    validate_parser.set_defaults(func=cmd_validate_config)

    list_parser = subparsers.add_parser("list-scope", help="List resolved backup scope")
    list_parser.add_argument("--config", required=True, help="Path to TOML config")
    list_parser.set_defaults(func=cmd_list_scope)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    configure_logging(args.verbose)
    try:
        return args.func(args)
    except Exception as exc:
        LOGGER.error("Backup failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
