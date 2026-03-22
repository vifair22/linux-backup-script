from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path


NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class IncludeExclude:
    dirs: tuple[Path, ...]
    files: tuple[Path, ...]


@dataclass(frozen=True)
class BackupSettings:
    destination_dir: Path
    tar_dir: Path
    name: str
    retain_count: int
    backend: str


@dataclass(frozen=True)
class CBackupSettings:
    binary: str
    repo_path: Path
    keep_snaps: int | None
    keep_daily: int | None
    keep_weekly: int | None
    keep_monthly: int | None
    keep_yearly: int | None
    auto_pack: bool | None
    auto_gc: bool | None
    auto_prune: bool | None
    verify_after: bool | None
    strict_meta: bool | None


@dataclass(frozen=True)
class GitSettings:
    enabled: bool
    repo_url: str
    branch: str
    max_file_size_bytes: int
    repo_local_path: Path
    remote_name: str
    committer_name: str
    committer_email: str
    auth_type: str
    ssh_command: str
    https_username: str
    https_token_env: str
    https_token: str


@dataclass(frozen=True)
class ExtrasSettings:
    enabled: bool
    folder: Path
    commands: tuple[str, ...]
    work_dir: Path


@dataclass(frozen=True)
class BackupConfig:
    include: IncludeExclude
    exclude: IncludeExclude
    git_include: IncludeExclude
    git_exclude: IncludeExclude
    backup: BackupSettings
    c_backup: CBackupSettings
    git: GitSettings
    extras: ExtrasSettings


def _normalize_abs_path(raw: str, field_name: str) -> Path:
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must contain strings")
    expanded = os.path.expanduser(raw)
    candidate = Path(os.path.normpath(expanded))
    if not candidate.is_absolute():
        raise ValueError(f"{field_name} path must be absolute: {raw}")
    return candidate


def _read_paths(section: dict, key: str, field_name: str) -> tuple[Path, ...]:
    values = section.get(key, [])
    if not isinstance(values, list):
        raise ValueError(f"{field_name} must be a list")
    return tuple(_normalize_abs_path(item, field_name) for item in values)


def _optional_int(raw: object, field_name: str, minimum: int) -> int | None:
    if raw is None:
        return None
    if not isinstance(raw, int) or raw < minimum:
        raise ValueError(f"{field_name} must be an integer >= {minimum}")
    return raw


def _optional_bool(raw: object, field_name: str) -> bool | None:
    if raw is None:
        return None
    if not isinstance(raw, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return raw


def load_config(path: Path) -> BackupConfig:
    with path.open("rb") as handle:
        raw = tomllib.load(handle)

    include_raw = raw.get("include", {})
    exclude_raw = raw.get("exclude", {})
    backup_raw = raw.get("backup", {})
    c_backup_raw = raw.get("c_backup", {})
    git_raw = raw.get("git", {})
    git_include_raw = raw.get("git_include", {})
    git_exclude_raw = raw.get("git_exclude", {})
    extras_raw = raw.get("extras", {})

    if not isinstance(include_raw, dict):
        raise ValueError("[include] must be a table")
    if not isinstance(exclude_raw, dict):
        raise ValueError("[exclude] must be a table")
    if not isinstance(backup_raw, dict):
        raise ValueError("[backup] must be a table")
    if not isinstance(c_backup_raw, dict):
        raise ValueError("[c_backup] must be a table")
    if not isinstance(git_raw, dict):
        raise ValueError("[git] must be a table")
    if not isinstance(git_include_raw, dict):
        raise ValueError("[git_include] must be a table")
    if not isinstance(git_exclude_raw, dict):
        raise ValueError("[git_exclude] must be a table")
    if not isinstance(extras_raw, dict):
        raise ValueError("[extras] must be a table")

    include = IncludeExclude(
        dirs=_read_paths(include_raw, "dirs", "include.dirs"),
        files=_read_paths(include_raw, "files", "include.files"),
    )
    exclude = IncludeExclude(
        dirs=_read_paths(exclude_raw, "dirs", "exclude.dirs"),
        files=_read_paths(exclude_raw, "files", "exclude.files"),
    )

    if not include.dirs and not include.files:
        raise ValueError("At least one include path must be configured")

    git_include = IncludeExclude(
        dirs=_read_paths(git_include_raw, "dirs", "git_include.dirs"),
        files=_read_paths(git_include_raw, "files", "git_include.files"),
    )
    git_exclude = IncludeExclude(
        dirs=_read_paths(git_exclude_raw, "dirs", "git_exclude.dirs"),
        files=_read_paths(git_exclude_raw, "files", "git_exclude.files"),
    )

    destination = _normalize_abs_path(
        backup_raw.get("destination_dir", ""),
        "backup.destination_dir",
    )
    tar_dir_raw = backup_raw.get("tar_dir")
    tar_dir = destination / "tars"
    if tar_dir_raw is not None:
        tar_dir = _normalize_abs_path(tar_dir_raw, "backup.tar_dir")

    name = backup_raw.get("name", "")
    if not isinstance(name, str) or not name:
        raise ValueError("backup.name must be a non-empty string")
    if not NAME_PATTERN.match(name):
        raise ValueError("backup.name may only contain letters, numbers, ., _, -")

    retain_count = backup_raw.get("retain_count")
    if not isinstance(retain_count, int) or retain_count < 1:
        raise ValueError("backup.retain_count must be an integer >= 1")

    backend = backup_raw.get("backend", "tar")
    if backend not in {"tar", "c-backup"}:
        raise ValueError("backup.backend must be one of: tar, c-backup")

    backup = BackupSettings(
        destination_dir=destination,
        tar_dir=tar_dir,
        name=name,
        retain_count=retain_count,
        backend=backend,
    )

    c_backup_binary = c_backup_raw.get("binary", "backup")
    c_backup_repo_path_raw = c_backup_raw.get("repo_path")
    c_backup_keep_snaps = _optional_int(c_backup_raw.get("keep_snaps"), "c_backup.keep_snaps", 1)
    c_backup_keep_daily = _optional_int(c_backup_raw.get("keep_daily"), "c_backup.keep_daily", 0)
    c_backup_keep_weekly = _optional_int(c_backup_raw.get("keep_weekly"), "c_backup.keep_weekly", 0)
    c_backup_keep_monthly = _optional_int(c_backup_raw.get("keep_monthly"), "c_backup.keep_monthly", 0)
    c_backup_keep_yearly = _optional_int(c_backup_raw.get("keep_yearly"), "c_backup.keep_yearly", 0)
    c_backup_auto_pack = _optional_bool(c_backup_raw.get("auto_pack"), "c_backup.auto_pack")
    c_backup_auto_gc = _optional_bool(c_backup_raw.get("auto_gc"), "c_backup.auto_gc")
    c_backup_auto_prune = _optional_bool(c_backup_raw.get("auto_prune"), "c_backup.auto_prune")
    c_backup_verify_after = _optional_bool(c_backup_raw.get("verify_after"), "c_backup.verify_after")
    c_backup_strict_meta = _optional_bool(c_backup_raw.get("strict_meta"), "c_backup.strict_meta")

    if not isinstance(c_backup_binary, str) or not c_backup_binary:
        raise ValueError("c_backup.binary must be a non-empty string")

    c_backup_repo_path = destination / "c-backup"
    if c_backup_repo_path_raw is not None:
        c_backup_repo_path = _normalize_abs_path(c_backup_repo_path_raw, "c_backup.repo_path")

    c_backup = CBackupSettings(
        binary=c_backup_binary,
        repo_path=c_backup_repo_path,
        keep_snaps=c_backup_keep_snaps,
        keep_daily=c_backup_keep_daily,
        keep_weekly=c_backup_keep_weekly,
        keep_monthly=c_backup_keep_monthly,
        keep_yearly=c_backup_keep_yearly,
        auto_pack=c_backup_auto_pack,
        auto_gc=c_backup_auto_gc,
        auto_prune=c_backup_auto_prune,
        verify_after=c_backup_verify_after,
        strict_meta=c_backup_strict_meta,
    )

    enabled = bool(git_raw.get("enabled", False))
    repo_url = git_raw.get("repo_url", "")
    branch = git_raw.get("branch", "main")
    max_file_size = git_raw.get("max_file_size_bytes", 5 * 1024 * 1024)
    local_path_value = git_raw.get("repo_local_path")
    remote_name = git_raw.get("remote_name", "origin")
    committer_name = git_raw.get("committer_name", "linux-backup")
    committer_email = git_raw.get("committer_email", "linux-backup@localhost")
    auth_type = git_raw.get("auth_type", "none")
    ssh_command = git_raw.get("ssh_command", "")
    https_username = git_raw.get("https_username", "x-access-token")
    https_token_env = git_raw.get("https_token_env", "GIT_BACKUP_TOKEN")
    https_token = git_raw.get("https_token", "")

    if not isinstance(repo_url, str):
        raise ValueError("git.repo_url must be a string")
    if not isinstance(branch, str) or not branch:
        raise ValueError("git.branch must be a non-empty string")
    if not isinstance(max_file_size, int) or max_file_size < 1:
        raise ValueError("git.max_file_size_bytes must be an integer >= 1")
    if not isinstance(remote_name, str) or not remote_name:
        raise ValueError("git.remote_name must be a non-empty string")
    if not NAME_PATTERN.match(remote_name):
        raise ValueError("git.remote_name may only contain letters, numbers, ., _, -")
    if not isinstance(committer_name, str) or not committer_name:
        raise ValueError("git.committer_name must be a non-empty string")
    if not isinstance(committer_email, str) or not committer_email:
        raise ValueError("git.committer_email must be a non-empty string")
    if auth_type not in {"none", "ssh_command", "https_token"}:
        raise ValueError("git.auth_type must be one of: none, ssh_command, https_token")
    if not isinstance(ssh_command, str):
        raise ValueError("git.ssh_command must be a string")
    if not isinstance(https_username, str) or not https_username:
        raise ValueError("git.https_username must be a non-empty string")
    if not isinstance(https_token_env, str) or not https_token_env:
        raise ValueError("git.https_token_env must be a non-empty string")
    if not isinstance(https_token, str):
        raise ValueError("git.https_token must be a string")
    if auth_type == "ssh_command" and not ssh_command:
        raise ValueError("git.ssh_command is required when git.auth_type = ssh_command")
    if auth_type == "https_token" and not repo_url:
        raise ValueError("git.repo_url is required when git.auth_type = https_token")

    repo_local_path = destination / "repo_local_path"
    if local_path_value is not None:
        repo_local_path = _normalize_abs_path(local_path_value, "git.repo_local_path")

    git = GitSettings(
        enabled=enabled,
        repo_url=repo_url,
        branch=branch,
        max_file_size_bytes=max_file_size,
        repo_local_path=repo_local_path,
        remote_name=remote_name,
        committer_name=committer_name,
        committer_email=committer_email,
        auth_type=auth_type,
        ssh_command=ssh_command,
        https_username=https_username,
        https_token_env=https_token_env,
        https_token=https_token,
    )

    extras_enabled = bool(extras_raw.get("enabled", False))
    extras_folder_raw = extras_raw.get("folder")
    extras_commands_raw = extras_raw.get("commands", [])
    extras_work_dir_raw = extras_raw.get("work_dir")

    extras_folder = destination / "extras" / "export"
    if extras_folder_raw is not None:
        extras_folder = _normalize_abs_path(extras_folder_raw, "extras.folder")
    if not isinstance(extras_commands_raw, list):
        raise ValueError("extras.commands must be a list of shell commands")
    extras_commands: list[str] = []
    for index, command in enumerate(extras_commands_raw):
        if not isinstance(command, str) or not command.strip():
            raise ValueError(f"extras.commands[{index}] must be a non-empty string")
        extras_commands.append(command)

    extras_work_dir = destination / "extras" / "work"
    if extras_work_dir_raw is not None:
        extras_work_dir = _normalize_abs_path(extras_work_dir_raw, "extras.work_dir")

    if extras_enabled and not extras_commands:
        raise ValueError("extras.commands must not be empty when extras.enabled = true")

    extras = ExtrasSettings(
        enabled=extras_enabled,
        folder=extras_folder,
        commands=tuple(extras_commands),
        work_dir=extras_work_dir,
    )

    return BackupConfig(
        include=include,
        exclude=exclude,
        git_include=git_include,
        git_exclude=git_exclude,
        backup=backup,
        c_backup=c_backup,
        git=git,
        extras=extras,
    )
