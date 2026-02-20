from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from backup_tool.config import BackupConfig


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


def _walk_collect(path: Path, collected: set[Path]) -> None:
    st = os.lstat(path)
    mode = st.st_mode
    collected.add(path)

    if not stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
        return

    with os.scandir(path) as entries:
        for entry in entries:
            child = path / entry.name
            _walk_collect(child, collected)


def resolve_scope(config: BackupConfig) -> ResolvedScope:
    include_candidates: set[Path] = set()

    for include_dir in config.include.dirs:
        if not include_dir.exists():
            raise FileNotFoundError(f"Include directory does not exist: {include_dir}")
        if not include_dir.is_dir():
            raise NotADirectoryError(f"Configured include.dirs entry is not a directory: {include_dir}")
        _walk_collect(include_dir, include_candidates)

    for include_file in config.include.files:
        if not include_file.exists():
            raise FileNotFoundError(f"Include file does not exist: {include_file}")
        if include_file.is_dir():
            raise IsADirectoryError(f"Configured include.files entry is a directory: {include_file}")
        include_candidates.add(include_file)

    excluded_files = set(config.exclude.files)
    excluded_dirs = set(config.exclude.dirs)

    final_paths = {
        candidate
        for candidate in include_candidates
        if candidate not in excluded_files
        and not any(_is_same_or_under(candidate, ex_dir) for ex_dir in excluded_dirs)
    }

    ordered = tuple(sorted(final_paths, key=lambda item: str(item)))
    return ResolvedScope(paths=ordered)
