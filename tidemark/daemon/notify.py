"""Desktop alerts for backups nobody is watching.

An automatic run has no window to show an error in, so a failure is sent to the
desktop notification service with ``notify-send`` (package ``libnotify-bin``).
Text passes through the secret redactor and is kept short. If ``notify-send``
is missing the run still records its failures in the history and the journal;
the caller is told the alert could not be shown.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Sequence

from tidemark.core.redact import redact
from tidemark.store.db import Database
from tidemark.store.repositories import SettingsRepo

ALERTS_KEY = "alerts.desktop"
MAX_NAMES = 3
MAX_REASON = 90

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def alerts_enabled(db: Database) -> bool:
    """On unless the person turned it off."""
    return (SettingsRepo(db).get(ALERTS_KEY) or "true").lower() != "false"


def set_alerts_enabled(db: Database, enabled: bool) -> None:
    SettingsRepo(db).set(ALERTS_KEY, "true" if enabled else "false")


def _short(text: str) -> str:
    one_line = " ".join(redact(text).split())
    if len(one_line) > MAX_REASON:
        one_line = one_line[: MAX_REASON - 1].rstrip() + "…"
    return one_line


def summarise_failures(failures: Sequence[tuple[str, str]]) -> tuple[str, str]:
    """Title and body for a notification about failed devices."""
    count = len(failures)
    title = "Tidemark: 1 backup failed" if count == 1 else f"Tidemark: {count} backups failed"
    lines = [f"{name}: {_short(reason)}" for name, reason in failures[:MAX_NAMES]]
    if count > MAX_NAMES:
        lines.append(f"and {count - MAX_NAMES} more")
    lines.append("Open Tidemark, History, for details.")
    return title, "\n".join(lines)


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)


def send_desktop(
    title: str,
    body: str,
    *,
    run: Runner = _default_runner,
    which: Callable[[str], str | None] = shutil.which,
) -> bool:
    """Show a notification. True if the notification service accepted it."""
    exe = which("notify-send")
    if exe is None:
        return False
    cmd = [
        exe, "--app-name=Tidemark", "--urgency=critical", "--icon=dialog-warning",
        "--", title, body,
    ]
    try:
        return run(cmd).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
