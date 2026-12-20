"""Save a stored snapshot as a plain file, for loading onto a device by hand.

The file holds exactly what Tidemark stored. For MikroTik RouterOS that is an
``/export terse`` script, which Winbox or a terminal loads with ``/import``.
A snapshot saved with secrets removed (``store_raw`` off) holds marker text in
place of passwords, so it cannot rebuild a device and is refused unless the
caller says otherwise.
"""

from __future__ import annotations

import os
from pathlib import Path

from tidemark.core.models import Snapshot
from tidemark.store.db import Database
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.repositories import DeviceRepo

SCRIPT_PROFILES = {"mikrotik_routeros": ".rsc"}

LOAD_HINTS = {
    "mikrotik_routeros": (
        "To load it: upload the file to the router (Winbox: Files, drag it in), "
        "open New Terminal and run:  /import file-name=<name> verbose=yes\n"
        "Passwords and keys are not in an export; set them again afterwards."
    ),
}


class ExportError(Exception):
    """A snapshot that cannot be exported; the message is written for the user."""


def read_snapshot_text(db: Database, config_repo: ConfigRepo, snap: Snapshot) -> str:
    """The stored text of ``snap``, or "" when it cannot be read."""
    if snap.commit_sha:
        device = DeviceRepo(db).get_by_id(snap.device_id)
        if device is None:
            return ""
        rel = f"{device.name}/running.cfg"
        if snap.kind == "pre_restore":
            try:
                rel = str(Path(snap.path).resolve().relative_to(config_repo.root))
            except ValueError:
                return ""
        try:
            return config_repo.read_at(snap.commit_sha, rel)
        except Exception:  # noqa: BLE001 - fall back to the file on disk
            pass
    try:
        return Path(snap.path).read_text(encoding="utf-8")
    except OSError:
        return ""


def suggested_filename(device_name: str, snap: Snapshot, profile_id: str) -> str:
    stamp = snap.taken_at_utc.strftime("%Y-%m-%d-%H%M")
    ext = SCRIPT_PROFILES.get(profile_id, ".cfg")
    return f"{device_name}-{stamp}{ext}"


def load_hint(profile_id: str) -> str:
    return LOAD_HINTS.get(profile_id, "")


def export_snapshot(
    db: Database,
    config_repo: ConfigRepo,
    snap: Snapshot,
    dest: Path,
    *,
    allow_redacted: bool = False,
    overwrite: bool = False,
) -> Path:
    """Write ``snap`` to ``dest`` (mode 0600, it may hold secrets). Returns the path."""
    if snap.is_redacted and not allow_redacted:
        raise ExportError(
            "This snapshot was saved with secrets removed, so it contains markers "
            "instead of passwords and cannot rebuild a device."
        )
    text = read_snapshot_text(db, config_repo, snap)
    if not text:
        raise ExportError("The stored text for this snapshot could not be read.")
    dest = Path(dest).expanduser()
    if dest.exists() and not overwrite:
        raise ExportError(f"{dest} already exists.")
    if not dest.parent.is_dir():
        raise ExportError(f"The folder {dest.parent} does not exist.")
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
        fh.write(text if text.endswith("\n") else text + "\n")
    os.chmod(dest, 0o600)
    return dest
