from __future__ import annotations

import os
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ArchiveEntry:
    source_path: Path
    arcname: str


@dataclass(frozen=True)
class ArchiveResult:
    archived_count: int
    skipped_socket_count: int
    skipped_fifo_count: int


def _arcname_for(path: Path) -> str:
    return str(path).lstrip("/")


def create_tar_lz4(
    paths: tuple[Path, ...],
    output_path: Path,
    extra_entries: tuple[ArchiveEntry, ...] = (),
) -> ArchiveResult:
    import lz4.frame

    archived_count = 0
    skipped_socket_count = 0
    skipped_fifo_count = 0

    with output_path.open("wb") as compressed_raw:
        with lz4.frame.LZ4FrameFile(compressed_raw, mode="wb") as lz4_stream:
            with tarfile.open(fileobj=lz4_stream, mode="w|") as archive:
                for path in paths:
                    st = os.lstat(path)
                    mode = st.st_mode

                    if stat.S_ISSOCK(mode):
                        skipped_socket_count += 1
                        continue
                    if stat.S_ISFIFO(mode):
                        skipped_fifo_count += 1
                        continue

                    archive.add(str(path), arcname=_arcname_for(path), recursive=False)
                    archived_count += 1

                for extra in extra_entries:
                    archive.add(str(extra.source_path), arcname=extra.arcname, recursive=False)
                    archived_count += 1

    return ArchiveResult(
        archived_count=archived_count,
        skipped_socket_count=skipped_socket_count,
        skipped_fifo_count=skipped_fifo_count,
    )
