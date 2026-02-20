from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path


SYSTEMD_DIR = Path("/etc/systemd/system")
SERVICE_NAME = "linux-backup.service"
TIMER_NAME = "linux-backup.timer"

WEEKDAYS = {
    "1": "Mon",
    "2": "Tue",
    "3": "Wed",
    "4": "Thu",
    "5": "Fri",
    "6": "Sat",
    "7": "Sun",
}

TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _run_systemctl(args: list[str], ignore_failure: bool = False) -> None:
    command = ["systemctl", *args]
    completed = subprocess.run(command, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        if ignore_failure:
            return
        raise RuntimeError(completed.stderr.strip() or f"systemctl {' '.join(args)} failed")


def resolve_cli_executable() -> Path | None:
    argv0 = Path(sys.argv[0])
    if argv0.is_absolute() and argv0.exists():
        return argv0.resolve()

    resolved = shutil.which(sys.argv[0])
    if resolved:
        return Path(resolved).resolve()
    return None


def _validate_time_of_day(value: str) -> str:
    if not TIME_PATTERN.match(value):
        raise ValueError("Time must be in 24-hour HH:MM format")
    return value


def _prompt_choice(prompt: str, choices: set[str]) -> str:
    while True:
        value = input(prompt).strip()
        if value in choices:
            return value
        print("Invalid selection. Try again.")


def _prompt_time_of_day() -> str:
    while True:
        value = input("Enter time of day (HH:MM, 24-hour): ").strip()
        try:
            return _validate_time_of_day(value)
        except ValueError:
            print("Invalid time. Example: 03:30")


def prompt_on_calendar() -> str:
    print("Select backup frequency:")
    print("  1) Daily")
    print("  2) Weekly")
    print("  3) Custom (raw systemd OnCalendar)")
    frequency = _prompt_choice("Enter choice [1-3]: ", {"1", "2", "3"})

    if frequency == "1":
        time_of_day = _prompt_time_of_day()
        return f"*-*-* {time_of_day}:00"

    if frequency == "2":
        print("Select weekday:")
        print("  1) Monday")
        print("  2) Tuesday")
        print("  3) Wednesday")
        print("  4) Thursday")
        print("  5) Friday")
        print("  6) Saturday")
        print("  7) Sunday")
        weekday_choice = _prompt_choice("Enter choice [1-7]: ", set(WEEKDAYS.keys()))
        time_of_day = _prompt_time_of_day()
        return f"{WEEKDAYS[weekday_choice]} *-*-* {time_of_day}:00"

    while True:
        raw = input("Enter raw OnCalendar value: ").strip()
        if raw:
            return raw
        print("OnCalendar value cannot be empty.")


def _service_content(config_path: Path) -> str:
    cli_exec = resolve_cli_executable()

    if cli_exec and cli_exec.exists():
        exec_start = f"{cli_exec} run --config {config_path}"
    else:
        python_exec = Path(sys.executable).resolve()
        exec_start = f"{python_exec} -m backup_tool.cli run --config {config_path}"

    return (
        "[Unit]\n"
        "Description=Linux backup job\n"
        "Wants=network-online.target\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        "User=root\n"
        "Group=root\n"
        "Nice=10\n"
        "IOSchedulingClass=best-effort\n"
        "IOSchedulingPriority=6\n"
        "EnvironmentFile=-/etc/linux-backup/linux-backup.env\n"
        f"ExecStart={exec_start}\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _timer_content(on_calendar: str) -> str:
    return (
        "[Unit]\n"
        "Description=Run linux-backup by schedule\n\n"
        "[Timer]\n"
        f"OnCalendar={on_calendar}\n"
        "Persistent=true\n"
        "RandomizedDelaySec=10m\n"
        "AccuracySec=1m\n"
        "Unit=linux-backup.service\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def install_systemd_integration(config_path: Path, on_calendar: str) -> tuple[Path, Path]:
    SYSTEMD_DIR.mkdir(parents=True, exist_ok=True)
    service_path = SYSTEMD_DIR / SERVICE_NAME
    timer_path = SYSTEMD_DIR / TIMER_NAME

    service_path.write_text(_service_content(config_path), encoding="utf-8")
    timer_path.write_text(_timer_content(on_calendar), encoding="utf-8")

    service_path.chmod(0o644)
    timer_path.chmod(0o644)

    _run_systemctl(["daemon-reload"])
    _run_systemctl(["enable", "--now", TIMER_NAME])
    return service_path, timer_path


def uninstall_systemd_integration() -> tuple[Path, Path]:
    service_path = SYSTEMD_DIR / SERVICE_NAME
    timer_path = SYSTEMD_DIR / TIMER_NAME

    _run_systemctl(["disable", "--now", TIMER_NAME], ignore_failure=True)

    if service_path.exists():
        service_path.unlink()
    if timer_path.exists():
        timer_path.unlink()

    _run_systemctl(["daemon-reload"])
    return service_path, timer_path
