"""Scheduled backups through a systemd user timer.

Tidemark has no background process of its own. A timer owned by the user's
systemd instance starts ``tidemark backup --all --unattended`` at a chosen
time and the process exits when it is done. ``Persistent=true`` makes systemd
run a missed backup at the next opportunity (the computer was off or asleep).

Credentials: an unattended run never prompts. It uses the system keyring, or
the encrypted file when ``TIDEMARK_PASSPHRASE_FILE`` names a mode-0600 file.
This module only writes that path into the unit; it never reads the file.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

UNIT_NAME = "tidemark-backup"
SERVICE_FILE = f"{UNIT_NAME}.service"
TIMER_FILE = f"{UNIT_NAME}.timer"

_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


class ScheduleError(Exception):
    """A scheduling request that cannot be carried out; the message is for the user."""


@dataclass(frozen=True)
class ScheduleStatus:
    installed: bool
    time: str | None = None
    enabled: bool = False
    next_run: str | None = None


def parse_time(value: str) -> str:
    """Return ``HH:MM`` (24-hour) or raise ``ScheduleError``."""
    m = _TIME_RE.match(value.strip())
    if not m:
        raise ScheduleError(f"time must look like 02:30 (24-hour clock), got {value!r}")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def _quote(text: str) -> str:
    # systemd expands % specifiers everywhere in a unit file.
    return '"' + text.replace("%", "%%").replace('"', '\\"') + '"'


def service_text(python: str, passphrase_file: Path | None = None) -> str:
    lines = [
        "[Unit]",
        "Description=Tidemark scheduled config backup",
        "",
        "[Service]",
        "Type=oneshot",
    ]
    if passphrase_file is not None:
        lines.append(f"Environment={_quote('TIDEMARK_PASSPHRASE_FILE=' + str(passphrase_file))}")
    lines.append(f"ExecStart={_quote(python)} -m tidemark.cli.main backup --all --unattended")
    return "\n".join(lines) + "\n"


def timer_text(hhmm: str) -> str:
    return (
        "[Unit]\n"
        "Description=Run the Tidemark backup every day\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar=*-*-* {hhmm}:00\n"
        "Persistent=true\n"
        f"Unit={SERVICE_FILE}\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def _systemctl(run: Runner, *args: str) -> subprocess.CompletedProcess[str]:
    return run(["systemctl", "--user", *args])


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    except FileNotFoundError as exc:
        raise ScheduleError(
            "systemctl was not found. Scheduled backups need systemd; "
            "on other systems run `tidemark backup --all --unattended` from cron."
        ) from exc


def install(
    time: str,
    *,
    passphrase_file: Path | None = None,
    python: str | None = None,
    directory: Path | None = None,
    run: Runner = _default_runner,
) -> ScheduleStatus:
    hhmm = parse_time(time)
    if passphrase_file is not None:
        passphrase_file = Path(passphrase_file).expanduser().resolve()
        try:
            mode = passphrase_file.stat().st_mode & 0o777
        except OSError as exc:
            raise ScheduleError(f"passphrase file {passphrase_file} cannot be read: {exc}") from exc
        if mode & 0o077:
            raise ScheduleError(
                f"passphrase file {passphrase_file} has permissions {oct(mode)}; "
                f"run chmod 600 on it first"
            )
    target = directory or unit_dir()
    target.mkdir(parents=True, exist_ok=True)
    (target / SERVICE_FILE).write_text(
        service_text(python or sys.executable, passphrase_file), encoding="utf-8",
    )
    (target / TIMER_FILE).write_text(timer_text(hhmm), encoding="utf-8")
    for cmd in (("daemon-reload",), ("enable", "--now", TIMER_FILE)):
        result = _systemctl(run, *cmd)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise ScheduleError(f"systemctl --user {' '.join(cmd)} failed: {detail}")
    return status(directory=target, run=run)


def remove(*, directory: Path | None = None, run: Runner = _default_runner) -> bool:
    """Disable and delete the timer. Returns False if nothing was installed."""
    target = directory or unit_dir()
    files = [target / SERVICE_FILE, target / TIMER_FILE]
    if not any(f.exists() for f in files):
        return False
    _systemctl(run, "disable", "--now", TIMER_FILE)
    for f in files:
        f.unlink(missing_ok=True)
    _systemctl(run, "daemon-reload")
    return True


def read_time(*, directory: Path | None = None) -> str | None:
    """The ``HH:MM`` a timer is installed for, or None. Reads the file only."""
    timer = (directory or unit_dir()) / TIMER_FILE
    try:
        text = timer.read_text("utf-8")
    except OSError:
        return None
    m = re.search(r"^OnCalendar=\*-\*-\* (\d\d:\d\d):00$", text, re.M)
    return m.group(1) if m else None


def next_occurrence(hhmm: str, now: datetime | None = None) -> datetime:
    """The next local date and time at which ``hhmm`` happens."""
    now = now or datetime.now()
    hour, minute = (int(part) for part in hhmm.split(":"))
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def status(*, directory: Path | None = None, run: Runner = _default_runner) -> ScheduleStatus:
    target = directory or unit_dir()
    timer = target / TIMER_FILE
    if not timer.exists():
        return ScheduleStatus(installed=False)
    when = read_time(directory=target)
    enabled = _systemctl(run, "is-enabled", TIMER_FILE).returncode == 0
    next_run = None
    listing = _systemctl(run, "list-timers", TIMER_FILE, "--no-legend")
    if listing.returncode == 0:
        text = listing.stdout.strip()
        if text:
            next_run = " ".join(text.split()[:4])
    return ScheduleStatus(installed=True, time=when, enabled=enabled, next_run=next_run)
