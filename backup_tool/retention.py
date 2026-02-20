from __future__ import annotations

from pathlib import Path


def select_backups_for_deletion(destination_dir: Path, backup_name: str, retain_count: int) -> list[Path]:
    pattern = f"*-{backup_name}.tar.lz4"
    archives = sorted(destination_dir.glob(pattern), key=lambda item: item.name)
    if len(archives) <= retain_count:
        return []
    return archives[: len(archives) - retain_count]


def prune_backups(destination_dir: Path, backup_name: str, retain_count: int) -> list[Path]:
    to_delete = select_backups_for_deletion(destination_dir, backup_name, retain_count)
    for archive in to_delete:
        archive.unlink()
    return to_delete
