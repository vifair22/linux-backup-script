from __future__ import annotations

import re
import shlex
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
        base_cmd = [str(cli_exec), "run", "--config", str(config_path)]
    else:
        python_exec = Path(sys.executable).resolve()
        base_cmd = [str(python_exec), "-m", "backup_tool.cli", "run", "--config", str(config_path)]

    base_exec = shlex.join(base_cmd)

    inhibit_exec = shutil.which("systemd-inhibit")
    if inhibit_exec:
        inhibit_cmd = shlex.join(
            [
                inhibit_exec,
                "--what=sleep",
                "--mode=block",
                "--why=linux-backup-active",
                *base_cmd,
            ]
        )
        fallback_cmd = f"{inhibit_cmd} || {base_exec}"
        exec_start = shlex.join(["/bin/sh", "-c", fallback_cmd])
    else:
        exec_start = base_exec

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


def _timer_content(on_calendar: str, wake_system: bool) -> str:
    wake_line = "WakeSystem=true\n" if wake_system else ""
    return (
        "[Unit]\n"
        "Description=Run linux-backup by schedule\n\n"
        "[Timer]\n"
        f"OnCalendar={on_calendar}\n"
        "Persistent=true\n"
        f"{wake_line}"
        "AccuracySec=1m\n"
        "Unit=linux-backup.service\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def install_systemd_integration(config_path: Path, on_calendar: str, wake_system: bool) -> tuple[Path, Path]:
    SYSTEMD_DIR.mkdir(parents=True, exist_ok=True)
    service_path = SYSTEMD_DIR / SERVICE_NAME
    timer_path = SYSTEMD_DIR / TIMER_NAME

    service_path.write_text(_service_content(config_path), encoding="utf-8")
    timer_path.write_text(_timer_content(on_calendar, wake_system), encoding="utf-8")

    service_path.chmod(0o644)
    timer_path.chmod(0o644)

    _run_systemctl(["daemon-reload"])
    _run_systemctl(["enable", "--now", TIMER_NAME])
    return service_path, timer_path


def prompt_wake_system() -> bool:
    while True:
        value = input("Enable wake from sleep/hibernate for timer? [y/N]: ").strip().lower()
        if value in {"", "n", "no"}:
            return False
        if value in {"y", "yes"}:
            return True
        print("Please enter y or n.")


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
