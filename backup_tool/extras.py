from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from backup_tool.config import ExtrasSettings


class ExtrasCommandError(RuntimeError):
    pass


@dataclass(frozen=True)
class ExtrasResult:
    file_map: dict[Path, Path]
    command_count: int
    persisted_dir: Path | None


def run_extras_commands(
    extras_settings: ExtrasSettings,
    backup_name: str,
) -> ExtrasResult:
    if not extras_settings.enabled:
        return ExtrasResult(file_map={}, command_count=0, persisted_dir=None)

    temp_parent = extras_settings.work_dir
    temp_parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="linux-backup-extras-", dir=str(temp_parent)) as run_dir_raw:
        run_dir = Path(run_dir_raw)

        for command in extras_settings.commands:
            completed = subprocess.run(
                command,
                cwd=run_dir,
                shell=True,
                executable="/bin/bash",
                text=True,
                capture_output=True,
                check=False,
            )
            if completed.returncode != 0:
                raise ExtrasCommandError(
                    "extras command failed: "
                    f"{command}\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
                )

        file_map: dict[Path, Path] = {}
        for root, _, files in os.walk(run_dir):
            root_path = Path(root)
            for file_name in files:
                source = root_path / file_name
                if not source.is_file():
                    continue
                rel = source.relative_to(run_dir)
                file_map[source] = rel

        persisted_dir = extras_settings.folder / backup_name
        if persisted_dir.exists():
            shutil.rmtree(persisted_dir)
        persisted_dir.mkdir(parents=True, exist_ok=True)

        persisted_map: dict[Path, Path] = {}
        for source, rel in file_map.items():
            persisted_path = persisted_dir / source.relative_to(run_dir)
            persisted_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, persisted_path)
            persisted_map[persisted_path] = Path(str(persisted_path).lstrip("/"))

        return ExtrasResult(
            file_map=persisted_map,
            command_count=len(extras_settings.commands),
            persisted_dir=persisted_dir,
        )
