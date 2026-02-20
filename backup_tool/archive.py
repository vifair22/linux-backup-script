from __future__ import annotations

import logging
import os
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


@dataclass(frozen=True)
class ArchiveEntry:
    source_path: Path
    arcname: str


@dataclass(frozen=True)
class ArchiveResult:
    archived_count: int
    skipped_socket_count: int
    skipped_fifo_count: int
    skipped_error_count: int


LOGGER = logging.getLogger("linux-backup")


def _arcname_for(path: Path) -> str:
    return str(path).lstrip("/")


def create_tar_lz4(
    paths: Iterable[Path],
    output_path: Path,
    extra_entries: tuple[ArchiveEntry, ...] = (),
) -> ArchiveResult:
    import lz4.frame

    archived_count = 0
    skipped_socket_count = 0
    skipped_fifo_count = 0
    skipped_error_count = 0

    with output_path.open("wb") as compressed_raw:
        with lz4.frame.LZ4FrameFile(compressed_raw, mode="wb") as lz4_stream:
            with tarfile.open(fileobj=lz4_stream, mode="w|") as archive:
                for path in paths:
                    try:
                        st = os.lstat(path)
                        mode = st.st_mode
                    except OSError as exc:
                        skipped_error_count += 1
                        LOGGER.warning("Skipping path in archive due to read error: %s (%s)", path, exc)
                        continue

                    if stat.S_ISSOCK(mode):
                        skipped_socket_count += 1
                        continue
                    if stat.S_ISFIFO(mode):
                        skipped_fifo_count += 1
                        continue

                    try:
                        archive.add(str(path), arcname=_arcname_for(path), recursive=False)
                        archived_count += 1
                    except (OSError, tarfile.TarError) as exc:
                        skipped_error_count += 1
                        LOGGER.warning("Skipping path in archive due to add error: %s (%s)", path, exc)

                for extra in extra_entries:
                    try:
                        archive.add(str(extra.source_path), arcname=extra.arcname, recursive=False)
                        archived_count += 1
                    except (OSError, tarfile.TarError) as exc:
                        skipped_error_count += 1
                        LOGGER.warning("Skipping extra file in archive due to add error: %s (%s)", extra.source_path, exc)

    return ArchiveResult(
        archived_count=archived_count,
        skipped_socket_count=skipped_socket_count,
        skipped_fifo_count=skipped_fifo_count,
        skipped_error_count=skipped_error_count,
    )
