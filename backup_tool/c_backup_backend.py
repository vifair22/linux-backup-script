from __future__ import annotations

import logging
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from backup_tool.config import CBackupSettings, IncludeExclude


LOGGER = logging.getLogger("linux-backup")


class CBackupError(RuntimeError):
    pass


@dataclass(frozen=True)
class CBackupRunResult:
    binary_path: Path
    repo_path: Path
    initialized_repo: bool


def _resolve_binary(binary: str) -> Path:
    if "/" in binary:
        candidate = Path(binary)
        if not candidate.exists():
            raise CBackupError(f"c-backup binary not found: {binary}")
        if not candidate.is_file():
            raise CBackupError(f"c-backup binary is not a file: {binary}")
        return candidate

    resolved = shutil.which(binary)
    if resolved is None:
        raise CBackupError(f"c-backup binary not found in PATH: {binary}")
    return Path(resolved)


def _run_c_backup_command(command: list[str]) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(command, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        rendered = shlex.join(command)
        raise CBackupError(
            f"c-backup command failed ({rendered})\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )
    return completed


def _is_repo_initialized(repo_path: Path) -> bool:
    return (repo_path / "format").exists()


def _append_optional_int_flag(command: list[str], flag: str, value: int | None) -> None:
    if value is not None:
        command.extend([flag, str(value)])


def _append_optional_bool_flag(command: list[str], true_flag: str, false_flag: str, value: bool | None) -> None:
    if value is None:
        return
    command.append(true_flag if value else false_flag)


def _sync_policy(binary_path: Path, repo_path: Path, policy: CBackupSettings, include: IncludeExclude, exclude: IncludeExclude) -> None:
    command = [str(binary_path), "policy", "--repo", str(repo_path), "set"]

    for path in include.dirs:
        command.extend(["--path", str(path)])
    for path in include.files:
        command.extend(["--path", str(path)])
    for path in exclude.dirs:
        command.extend(["--exclude", str(path)])
    for path in exclude.files:
        command.extend(["--exclude", str(path)])

    _append_optional_int_flag(command, "--keep-snaps", policy.keep_snaps)
    _append_optional_int_flag(command, "--keep-daily", policy.keep_daily)
    _append_optional_int_flag(command, "--keep-weekly", policy.keep_weekly)
    _append_optional_int_flag(command, "--keep-monthly", policy.keep_monthly)
    _append_optional_int_flag(command, "--keep-yearly", policy.keep_yearly)

    _append_optional_bool_flag(command, "--auto-pack", "--no-auto-pack", policy.auto_pack)
    _append_optional_bool_flag(command, "--auto-gc", "--no-auto-gc", policy.auto_gc)
    _append_optional_bool_flag(command, "--auto-prune", "--no-auto-prune", policy.auto_prune)
    _append_optional_bool_flag(command, "--verify-after", "--no-verify-after", policy.verify_after)
    _append_optional_bool_flag(command, "--strict-meta", "--no-strict-meta", policy.strict_meta)

    _run_c_backup_command(command)


def run_c_backup(
    settings: CBackupSettings,
    include: IncludeExclude,
    exclude: IncludeExclude,
) -> CBackupRunResult:
    binary_path = _resolve_binary(settings.binary)
    repo_path = settings.repo_path
    repo_path.parent.mkdir(parents=True, exist_ok=True)

    initialized_repo = False
    if not _is_repo_initialized(repo_path):
        _run_c_backup_command([str(binary_path), "init", "--repo", str(repo_path)])
        initialized_repo = True
        LOGGER.info("Initialized c-backup repo at %s", repo_path)

    _sync_policy(binary_path, repo_path, settings, include, exclude)
    LOGGER.info(
        "Synced c-backup policy: include=%d exclude=%d",
        len(include.dirs) + len(include.files),
        len(exclude.dirs) + len(exclude.files),
    )

    _run_c_backup_command([str(binary_path), "run", "--repo", str(repo_path)])

    return CBackupRunResult(
        binary_path=binary_path,
        repo_path=repo_path,
        initialized_repo=initialized_repo,
    )
