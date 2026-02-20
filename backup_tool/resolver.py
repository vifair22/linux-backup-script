from __future__ import annotations

import json
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from backup_tool.config import BackupConfig, IncludeExclude


LOGGER = logging.getLogger("linux-backup")


@dataclass(frozen=True)
class ResolvedScope:
    paths: tuple[Path, ...]


def _is_same_or_under(path: Path, root: Path) -> bool:
    if path == root:
        return True
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _is_excluded(path: Path, excluded_files: set[Path], excluded_dirs: tuple[Path, ...]) -> bool:
    if path in excluded_files:
        return True
    return any(_is_same_or_under(path, ex_dir) for ex_dir in excluded_dirs)


def _read_cache(cache_file: Path | None) -> dict[str, dict] | None:
    if cache_file is None or not cache_file.exists():
        return None
    try:
        with cache_file.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    dirs = payload.get("dirs")
    if not isinstance(dirs, dict):
        return None
    return dirs


def _write_cache(cache_file: Path | None, dirs: dict[str, dict]) -> None:
    if cache_file is None:
        return
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        with cache_file.open("w", encoding="utf-8") as handle:
            json.dump({"version": 1, "dirs": dirs}, handle, separators=(",", ":"))
    except OSError as exc:
        LOGGER.warning("Failed to persist scope cache %s (%s)", cache_file, exc)


def _walk_dir(
    path: Path,
    seen: set[Path],
    excluded_files: set[Path],
    excluded_dirs: tuple[Path, ...],
    cache_old: dict[str, dict] | None,
    cache_new: dict[str, dict],
) -> Iterator[Path]:
    if _is_excluded(path, excluded_files, excluded_dirs):
        return

    try:
        st = os.lstat(path)
    except OSError as exc:
        LOGGER.warning("Skipping path during scope resolution due to read error: %s (%s)", path, exc)
        return

    if path not in seen:
        seen.add(path)
        yield path

    mode = st.st_mode
    if not stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
        return

    cache_key = str(path)
    cache_entry = cache_old.get(cache_key) if cache_old else None
    signature = {
        "dev": st.st_dev,
        "ino": st.st_ino,
        "mtime_ns": st.st_mtime_ns,
    }

    children: list[dict[str, str]]
    if (
        isinstance(cache_entry, dict)
        and cache_entry.get("dev") == signature["dev"]
        and cache_entry.get("ino") == signature["ino"]
        and cache_entry.get("mtime_ns") == signature["mtime_ns"]
        and isinstance(cache_entry.get("children"), list)
    ):
        children = cache_entry["children"]
    else:
        children = []
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    kind = "other"
                    try:
                        if entry.is_symlink():
                            kind = "symlink"
                        elif entry.is_dir(follow_symlinks=False):
                            kind = "dir"
                        elif entry.is_file(follow_symlinks=False):
                            kind = "file"
                    except OSError:
                        kind = "other"
                    children.append({"name": entry.name, "kind": kind})
        except OSError as exc:
            LOGGER.warning("Skipping directory during scope resolution due to read error: %s (%s)", path, exc)
            children = []

    cache_new[cache_key] = {
        "dev": signature["dev"],
        "ino": signature["ino"],
        "mtime_ns": signature["mtime_ns"],
        "children": children,
    }

    for child in children:
        name = child.get("name")
        kind = child.get("kind")
        if not isinstance(name, str) or not isinstance(kind, str):
            continue
        child_path = path / name
        if _is_excluded(child_path, excluded_files, excluded_dirs):
            continue

        if kind == "dir":
            yield from _walk_dir(child_path, seen, excluded_files, excluded_dirs, cache_old, cache_new)
            continue

        if child_path in seen:
            continue
        seen.add(child_path)
        yield child_path


def iter_resolved_paths(
    include: IncludeExclude,
    exclude: IncludeExclude,
    cache_file: Path | None = None,
) -> Iterator[Path]:
    cache_old = _read_cache(cache_file)
    cache_new: dict[str, dict] = {}

    seen: set[Path] = set()
    excluded_files = set(exclude.files)
    excluded_dirs = tuple(exclude.dirs)

    try:
        for include_dir in include.dirs:
            if not include_dir.exists():
                raise FileNotFoundError(f"Include directory does not exist: {include_dir}")
            if not include_dir.is_dir():
                raise NotADirectoryError(f"Configured include.dirs entry is not a directory: {include_dir}")
            yield from _walk_dir(include_dir, seen, excluded_files, excluded_dirs, cache_old, cache_new)

        for include_file in include.files:
            if not include_file.exists():
                raise FileNotFoundError(f"Include file does not exist: {include_file}")
            if include_file.is_dir():
                raise IsADirectoryError(f"Configured include.files entry is a directory: {include_file}")
            if _is_excluded(include_file, excluded_files, excluded_dirs):
                continue
            if include_file in seen:
                continue
            seen.add(include_file)
            yield include_file
    finally:
        _write_cache(cache_file, cache_new)


def resolve_paths(include: IncludeExclude, exclude: IncludeExclude, cache_file: Path | None = None) -> ResolvedScope:
    ordered = tuple(sorted(iter_resolved_paths(include, exclude, cache_file=cache_file), key=lambda item: str(item)))
    return ResolvedScope(paths=ordered)


def resolve_scope(config: BackupConfig) -> ResolvedScope:
    return resolve_paths(config.include, config.exclude)
