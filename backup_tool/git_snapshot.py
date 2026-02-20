from __future__ import annotations

import base64
import logging
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from backup_tool.config import GitSettings


GIT_BINARY_CHECK_BYTES = 8000
LOGGER = logging.getLogger("linux-backup")


class GitSnapshotError(RuntimeError):
    pass


@dataclass(frozen=True)
class GitSnapshotResult:
    considered_files: int
    included_files: int
    skipped_large_files: int
    skipped_binary_files: int
    committed: bool
    pushed: bool
    commit_hash: str | None


@dataclass(frozen=True)
class GitSnapshotPlan:
    considered_files: int
    included_files: int
    skipped_large_files: int
    skipped_binary_files: int


@dataclass(frozen=True)
class GitSnapshotEstimate:
    considered_files: int
    included_files: int
    skipped_large_files: int
    skipped_binary_files: int
    included_bytes: int


def _run_git(
    args: list[str],
    repo_path: Path | None = None,
    env: dict[str, str] | None = None,
    git_configs: list[tuple[str, str]] | None = None,
) -> subprocess.CompletedProcess:
    command = ["git"]
    if repo_path is not None:
        command.extend(["-C", str(repo_path)])
    if git_configs:
        for key, value in git_configs:
            command.extend(["-c", f"{key}={value}"])
    command.extend(args)
    return subprocess.run(command, text=True, capture_output=True, env=env, check=False)


def _build_git_env(git_settings: GitSettings) -> dict[str, str]:
    env = os.environ.copy()
    if git_settings.auth_type == "ssh_command":
        env["GIT_SSH_COMMAND"] = git_settings.ssh_command
    return env


def _resolve_https_token(git_settings: GitSettings) -> str:
    if git_settings.https_token:
        return git_settings.https_token
    token = os.environ.get(git_settings.https_token_env, "")
    if token:
        return token
    raise GitSnapshotError(
        "Missing HTTPS token: set git.https_token in config or export "
        f"{git_settings.https_token_env}"
    )


def _build_git_configs(git_settings: GitSettings) -> list[tuple[str, str]]:
    if git_settings.auth_type != "https_token":
        return []

    parts = urlsplit(git_settings.repo_url)
    if parts.scheme != "https":
        raise GitSnapshotError("git.auth_type=https_token requires an https repo_url")

    token = _resolve_https_token(git_settings)
    credentials = f"{git_settings.https_username}:{token}".encode("utf-8")
    auth_header = "Authorization: Basic " + base64.b64encode(credentials).decode("ascii")
    return [("http.extraHeader", auth_header)]


def _set_local_identity(git_settings: GitSettings, repo_path: Path, git_env: dict[str, str]) -> None:
    set_name = _run_git(["config", "user.name", git_settings.committer_name], repo_path=repo_path, env=git_env)
    if set_name.returncode != 0:
        raise GitSnapshotError(set_name.stderr.strip() or "git config user.name failed")

    set_email = _run_git(["config", "user.email", git_settings.committer_email], repo_path=repo_path, env=git_env)
    if set_email.returncode != 0:
        raise GitSnapshotError(set_email.stderr.strip() or "git config user.email failed")

    if git_settings.auth_type == "ssh_command":
        set_ssh = _run_git(["config", "core.sshCommand", git_settings.ssh_command], repo_path=repo_path, env=git_env)
        if set_ssh.returncode != 0:
            raise GitSnapshotError(set_ssh.stderr.strip() or "git config core.sshCommand failed")
    else:
        _run_git(["config", "--unset-all", "core.sshCommand"], repo_path=repo_path, env=git_env)


def _remote_branch_exists(remote_name: str, branch: str, repo_path: Path, git_env: dict[str, str]) -> bool:
    check = _run_git(
        ["rev-parse", "--verify", "--quiet", f"refs/remotes/{remote_name}/{branch}"],
        repo_path=repo_path,
        env=git_env,
    )
    return check.returncode == 0


def _local_branch_exists(
    branch: str,
    repo_path: Path,
    git_env: dict[str, str],
    git_configs: list[tuple[str, str]],
) -> bool:
    check = _run_git(
        ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        repo_path=repo_path,
        env=git_env,
        git_configs=git_configs,
    )
    return check.returncode == 0


def _set_upstream_if_available(
    remote_name: str,
    branch: str,
    repo_path: Path,
    git_env: dict[str, str],
    git_configs: list[tuple[str, str]],
) -> None:
    if not _remote_branch_exists(remote_name, branch, repo_path, git_env):
        return
    set_upstream = _run_git(
        ["branch", "--set-upstream-to", f"{remote_name}/{branch}", branch],
        repo_path=repo_path,
        env=git_env,
        git_configs=git_configs,
    )
    if set_upstream.returncode != 0:
        raise GitSnapshotError(set_upstream.stderr.strip() or "git branch --set-upstream-to failed")


def _ensure_repo(git_settings: GitSettings, repo_path: Path) -> tuple[Path, dict[str, str], list[tuple[str, str]]]:
    git_env = _build_git_env(git_settings)
    git_configs = _build_git_configs(git_settings)
    remote_repo_url = git_settings.repo_url.strip()

    if (repo_path / ".git").exists():
        if remote_repo_url:
            current_remote = _run_git(
                ["remote", "get-url", git_settings.remote_name],
                repo_path=repo_path,
                env=git_env,
                git_configs=git_configs,
            )
            if current_remote.returncode != 0:
                add_remote = _run_git(
                    ["remote", "add", git_settings.remote_name, remote_repo_url],
                    repo_path=repo_path,
                    env=git_env,
                    git_configs=git_configs,
                )
                if add_remote.returncode != 0:
                    raise GitSnapshotError(add_remote.stderr.strip() or "git remote add failed")
            elif current_remote.stdout.strip() != remote_repo_url:
                set_remote = _run_git(
                    ["remote", "set-url", git_settings.remote_name, remote_repo_url],
                    repo_path=repo_path,
                    env=git_env,
                    git_configs=git_configs,
                )
                if set_remote.returncode != 0:
                    raise GitSnapshotError(set_remote.stderr.strip() or "git remote set-url failed")

            fetch = _run_git(
                ["fetch", git_settings.remote_name],
                repo_path=repo_path,
                env=git_env,
                git_configs=git_configs,
            )
            if fetch.returncode != 0:
                raise GitSnapshotError(fetch.stderr.strip() or "git fetch failed")

            checkout = _run_git(
                ["checkout", git_settings.branch],
                repo_path=repo_path,
                env=git_env,
                git_configs=git_configs,
            )
            if checkout.returncode != 0:
                branch_exists_local = _local_branch_exists(
                    git_settings.branch,
                    repo_path,
                    git_env,
                    git_configs,
                )
                if branch_exists_local:
                    raise GitSnapshotError(checkout.stderr.strip() or "git checkout failed")

                if _remote_branch_exists(git_settings.remote_name, git_settings.branch, repo_path, git_env):
                    create_branch = _run_git(
                        ["checkout", "-b", git_settings.branch, f"{git_settings.remote_name}/{git_settings.branch}"],
                        repo_path=repo_path,
                        env=git_env,
                        git_configs=git_configs,
                    )
                else:
                    create_branch = _run_git(
                        ["checkout", "-b", git_settings.branch],
                        repo_path=repo_path,
                        env=git_env,
                        git_configs=git_configs,
                    )
                if create_branch.returncode != 0:
                    raise GitSnapshotError(create_branch.stderr.strip() or "git checkout failed")

            if _remote_branch_exists(git_settings.remote_name, git_settings.branch, repo_path, git_env):
                pull = _run_git(
                    ["pull", "--ff-only", git_settings.remote_name, git_settings.branch],
                    repo_path=repo_path,
                    env=git_env,
                    git_configs=git_configs,
                )
                if pull.returncode != 0:
                    raise GitSnapshotError(pull.stderr.strip() or "git pull failed")

            _set_upstream_if_available(
                git_settings.remote_name,
                git_settings.branch,
                repo_path,
                git_env,
                git_configs,
            )
        else:
            checkout = _run_git(
                ["checkout", git_settings.branch],
                repo_path=repo_path,
                env=git_env,
                git_configs=git_configs,
            )
            if checkout.returncode != 0:
                branch_exists_local = _local_branch_exists(
                    git_settings.branch,
                    repo_path,
                    git_env,
                    git_configs,
                )
                if branch_exists_local:
                    raise GitSnapshotError(checkout.stderr.strip() or "git checkout failed")

                create_branch = _run_git(
                    ["checkout", "-b", git_settings.branch],
                    repo_path=repo_path,
                    env=git_env,
                    git_configs=git_configs,
                )
                if create_branch.returncode != 0:
                    raise GitSnapshotError(create_branch.stderr.strip() or "git checkout failed")

        _set_local_identity(git_settings, repo_path, git_env)
        return repo_path, git_env, git_configs

    repo_path.parent.mkdir(parents=True, exist_ok=True)
    if remote_repo_url:
        clone = _run_git(
            ["clone", "--branch", git_settings.branch, "--single-branch", remote_repo_url, str(repo_path)],
            env=git_env,
            git_configs=git_configs,
        )
        if clone.returncode != 0:
            raise GitSnapshotError(clone.stderr.strip() or "git clone failed")
        _set_local_identity(git_settings, repo_path, git_env)
        return repo_path, git_env, git_configs

    repo_path.mkdir(parents=True, exist_ok=True)
    init = _run_git(["init"], repo_path=repo_path, env=git_env)
    if init.returncode != 0:
        raise GitSnapshotError(init.stderr.strip() or "git init failed")
    create_branch = _run_git(["checkout", "-b", git_settings.branch], repo_path=repo_path, env=git_env)
    if create_branch.returncode != 0:
        raise GitSnapshotError(create_branch.stderr.strip() or "git checkout failed")
    _set_local_identity(git_settings, repo_path, git_env)
    return repo_path, git_env, git_configs


def _is_diffable_text(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            sample = handle.read(GIT_BINARY_CHECK_BYTES)
    except OSError as exc:
        LOGGER.warning("Skipping file in git snapshot due to read error: %s (%s)", path, exc)
        return False
    return b"\x00" not in sample


def _contains_git_dir(path: Path) -> bool:
    return ".git" in path.parts


def _copy_snapshot(desired: dict[Path, Path], repo_path: Path) -> None:
    keep_paths = {repo_path / rel_path for rel_path in desired}

    for root, dirs, files in os.walk(repo_path, topdown=False):
        root_path = Path(root)
        if root_path == repo_path / ".git" or (repo_path / ".git") in root_path.parents:
            continue

        for name in files:
            file_path = root_path / name
            if file_path not in keep_paths:
                file_path.unlink()

        for name in dirs:
            dir_path = root_path / name
            if dir_path == repo_path / ".git" or (repo_path / ".git") in dir_path.parents:
                continue
            if not any(parent == dir_path for parent in keep_paths) and not any(child.is_relative_to(dir_path) for child in keep_paths):
                try:
                    dir_path.rmdir()
                except OSError:
                    pass

    for rel_path, source_path in desired.items():
        destination = repo_path / rel_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() and destination.is_file():
            try:
                src_stat = source_path.stat()
                dst_stat = destination.stat()
            except OSError as exc:
                LOGGER.warning("Skipping file in git snapshot due to stat error: %s (%s)", source_path, exc)
                continue
            if src_stat.st_size == dst_stat.st_size and src_stat.st_mtime_ns == dst_stat.st_mtime_ns:
                continue
        elif destination.exists():
            destination.unlink()
        try:
            shutil.copy2(source_path, destination)
        except OSError as exc:
            LOGGER.warning("Skipping file in git snapshot due to copy error: %s (%s)", source_path, exc)


def _remove_gitlink_entries(
    repo_path: Path,
    git_env: dict[str, str],
    git_configs: list[tuple[str, str]],
) -> None:
    tracked = _run_git(["ls-files", "-s"], repo_path=repo_path, env=git_env, git_configs=git_configs)
    if tracked.returncode != 0:
        raise GitSnapshotError(tracked.stderr.strip() or "git ls-files failed")

    gitlinks: list[str] = []
    for line in tracked.stdout.splitlines():
        if not line:
            continue
        meta, _, path = line.partition("\t")
        mode = meta.split()[0]
        if mode == "160000" and path:
            gitlinks.append(path)

    for gitlink_path in gitlinks:
        rm_cached = _run_git(
            ["rm", "--cached", "-r", "--", gitlink_path],
            repo_path=repo_path,
            env=git_env,
            git_configs=git_configs,
        )
        if rm_cached.returncode != 0:
            raise GitSnapshotError(rm_cached.stderr.strip() or f"git rm --cached failed for {gitlink_path}")

        fs_path = repo_path / gitlink_path
        if fs_path.is_symlink() or fs_path.is_file():
            fs_path.unlink(missing_ok=True)
        elif fs_path.is_dir():
            shutil.rmtree(fs_path, ignore_errors=True)


def run_git_snapshot(
    git_settings: GitSettings,
    candidate_paths: tuple[Path, ...],
    timestamp: str,
    backup_name: str,
    default_repo_path_parent: Path,
    extra_files: dict[Path, Path] | None = None,
) -> GitSnapshotResult:
    if not git_settings.enabled:
        return GitSnapshotResult(0, 0, 0, 0, False, False, None)

    repo_path = git_settings.repo_local_path or (default_repo_path_parent / ".git-snapshot-repo")
    repo_path, git_env, git_configs = _ensure_repo(git_settings, repo_path)

    desired, plan = _select_diffable_files(candidate_paths, git_settings.max_file_size_bytes)
    considered_files = plan.considered_files
    included_files = plan.included_files
    skipped_large_files = plan.skipped_large_files
    skipped_binary_files = plan.skipped_binary_files

    if extra_files:
        for source, target_rel in extra_files.items():
            desired[target_rel] = source

    _copy_snapshot(desired, repo_path)

    _remove_gitlink_entries(repo_path, git_env, git_configs)

    add = _run_git(["add", "-A"], repo_path=repo_path, env=git_env, git_configs=git_configs)
    if add.returncode != 0:
        raise GitSnapshotError(add.stderr.strip() or "git add failed")

    has_changes = _run_git(["diff", "--cached", "--quiet"], repo_path=repo_path, env=git_env, git_configs=git_configs)
    if has_changes.returncode == 0:
        pushed = False
        if git_settings.repo_url:
            push = _run_git(
                ["push", "-u", git_settings.remote_name, git_settings.branch],
                repo_path=repo_path,
                env=git_env,
                git_configs=git_configs,
            )
            if push.returncode != 0:
                raise GitSnapshotError(push.stderr.strip() or "git push failed")
            pushed = True
        return GitSnapshotResult(
            considered_files=considered_files,
            included_files=included_files,
            skipped_large_files=skipped_large_files,
            skipped_binary_files=skipped_binary_files,
            committed=False,
            pushed=pushed,
            commit_hash=None,
        )
    if has_changes.returncode != 1:
        raise GitSnapshotError(has_changes.stderr.strip() or "git diff --cached check failed")

    git_env["GIT_AUTHOR_NAME"] = git_settings.committer_name
    git_env["GIT_AUTHOR_EMAIL"] = git_settings.committer_email
    git_env["GIT_COMMITTER_NAME"] = git_settings.committer_name
    git_env["GIT_COMMITTER_EMAIL"] = git_settings.committer_email

    message = f"backup snapshot {timestamp} ({backup_name})"
    commit = _run_git(["commit", "-m", message], repo_path=repo_path, env=git_env, git_configs=git_configs)
    if commit.returncode != 0:
        raise GitSnapshotError(commit.stderr.strip() or "git commit failed")

    commit_hash = _run_git(["rev-parse", "HEAD"], repo_path=repo_path, env=git_env, git_configs=git_configs)
    if commit_hash.returncode != 0:
        raise GitSnapshotError(commit_hash.stderr.strip() or "git rev-parse failed")

    if git_settings.repo_url:
        push = _run_git(
            ["push", "-u", git_settings.remote_name, git_settings.branch],
            repo_path=repo_path,
            env=git_env,
            git_configs=git_configs,
        )
        if push.returncode != 0:
            raise GitSnapshotError(push.stderr.strip() or "git push failed")
        pushed = True
    else:
        pushed = False

    return GitSnapshotResult(
        considered_files=considered_files,
        included_files=included_files,
        skipped_large_files=skipped_large_files,
        skipped_binary_files=skipped_binary_files,
        committed=True,
        pushed=pushed,
        commit_hash=commit_hash.stdout.strip(),
    )


def analyze_git_candidates(candidate_paths: tuple[Path, ...], max_file_size_bytes: int) -> GitSnapshotPlan:
    _, plan = _select_diffable_files(candidate_paths, max_file_size_bytes)
    return plan


def estimate_git_snapshot(candidate_paths: tuple[Path, ...], max_file_size_bytes: int) -> GitSnapshotEstimate:
    considered_files = 0
    included_files = 0
    skipped_large_files = 0
    skipped_binary_files = 0
    included_bytes = 0

    for path in candidate_paths:
        if not path.exists():
            continue
        try:
            st = os.lstat(path)
        except OSError as exc:
            LOGGER.warning("Skipping file in git snapshot estimate due to stat error: %s (%s)", path, exc)
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if _contains_git_dir(path):
            continue

        considered_files += 1
        if st.st_size > max_file_size_bytes:
            skipped_large_files += 1
            continue
        if not _is_diffable_text(path):
            skipped_binary_files += 1
            continue

        included_files += 1
        included_bytes += st.st_size

    return GitSnapshotEstimate(
        considered_files=considered_files,
        included_files=included_files,
        skipped_large_files=skipped_large_files,
        skipped_binary_files=skipped_binary_files,
        included_bytes=included_bytes,
    )


def _select_diffable_files(
    candidate_paths: tuple[Path, ...],
    max_file_size_bytes: int,
) -> tuple[dict[Path, Path], GitSnapshotPlan]:
    considered_files = 0
    included_files = 0
    skipped_large_files = 0
    skipped_binary_files = 0
    desired: dict[Path, Path] = {}

    for path in candidate_paths:
        if not path.exists():
            continue
        try:
            st = os.lstat(path)
        except OSError as exc:
            LOGGER.warning("Skipping file in git snapshot due to stat error: %s (%s)", path, exc)
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if _contains_git_dir(path):
            continue

        considered_files += 1

        if st.st_size > max_file_size_bytes:
            skipped_large_files += 1
            continue

        if not _is_diffable_text(path):
            skipped_binary_files += 1
            continue

        included_files += 1
        rel_path = Path(str(path).lstrip("/"))
        desired[rel_path] = path

    return (
        desired,
        GitSnapshotPlan(
            considered_files=considered_files,
            included_files=included_files,
            skipped_large_files=skipped_large_files,
            skipped_binary_files=skipped_binary_files,
        ),
    )
