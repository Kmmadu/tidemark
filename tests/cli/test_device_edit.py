"""``tidemark device edit / remove / enable / disable`` end to end.

The CLI is driven via ``main([...])``. XDG dirs point at a tmp tree so the
real config is not touched. All four commands exit 0 or 1 and print a
readable message; none raises.

These are the CLI half of 4l; the store half (validation on add/update,
delete refusal) is tested in tests/store/test_device_repo.py. The two
overlap in DeviceRepo.delete, but only here do we exercise the CLI's
try/except and its user-facing text.
"""

from __future__ import annotations

import builtins
from pathlib import Path

import pytest

from tidemark.cli.main import main
from tidemark.core.models import Device
from tidemark.store.db import Database
from tidemark.store.paths import default_paths
from tidemark.store.repositories import DeviceRepo
from tidemark.store.restore_attempts import RestoreAttemptsRepo


def _add(
    *,
    name: str = "r1",
    host: str = "10.0.0.1",
    port: int = 22,
    profile: str = "cisco_ios",
) -> None:
    db = Database(default_paths().db_path)
    try:
        DeviceRepo(db).add(Device(
            name=name, host=host, port=port, profile_id=profile,
            credential_ref="default",
        ))
    finally:
        db.close()


def _seed(tmp_xdg: Path) -> None:
    """``tidemark init`` and one device, in the tmp XDG tree."""
    assert main(["init"]) == 0
    _add()


def _get(name: str = "r1") -> Device:
    db = Database(default_paths().db_path)
    try:
        d = DeviceRepo(db).get_by_name(name)
        assert d is not None
        return d
    finally:
        db.close()


# ── edit ──────────────────────────────────────────────────────────────────

def test_device_edit_changes_host(tmp_xdg: Path) -> None:
    _seed(tmp_xdg)
    rc = main(["device", "edit", "r1", "--host", "10.0.0.5"])
    assert rc == 0
    assert _get().host == "10.0.0.5"
    # Fields not passed are unchanged.
    assert _get().port == 22
    assert _get().profile_id == "cisco_ios"


def test_device_edit_rejects_bad_port(tmp_xdg: Path) -> None:
    _seed(tmp_xdg)
    rc = main(["device", "edit", "r1", "--port", "0"])
    assert rc == 1
    # Nothing changed.
    assert _get().port == 22


def test_device_edit_unknown_device(tmp_xdg: Path) -> None:
    _seed(tmp_xdg)
    rc = main(["device", "edit", "nope", "--host", "10.0.0.5"])
    assert rc == 1


# ── remove ────────────────────────────────────────────────────────────────

def test_device_remove_with_yes(tmp_xdg: Path) -> None:
    _seed(tmp_xdg)
    rc = main(["device", "remove", "r1", "--yes"])
    assert rc == 0
    db = Database(default_paths().db_path)
    try:
        assert DeviceRepo(db).get_by_name("r1") is None
    finally:
        db.close()


def test_device_remove_refused_on_restore_history(tmp_xdg: Path) -> None:
    _seed(tmp_xdg)
    db = Database(default_paths().db_path)
    try:
        d = DeviceRepo(db).get_by_name("r1")
        assert d is not None and d.id is not None
        RestoreAttemptsRepo(db).begin(d.id, None, "operator", "plan-hash")
    finally:
        db.close()
    rc = main(["device", "remove", "r1", "--yes"])
    assert rc == 1
    # Still there.
    assert _get().name == "r1"


# ── enable / disable ──────────────────────────────────────────────────────

def test_device_disable_and_enable(tmp_xdg: Path) -> None:
    _seed(tmp_xdg)
    assert main(["device", "disable", "r1"]) == 0
    assert _get().enabled is False
    assert main(["device", "enable", "r1"]) == 0
    assert _get().enabled is True


# ── remove: the hint and the no-terminal case ─────────────────────────────

def test_device_remove_refusal_prints_the_disable_command(
    tmp_xdg: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(tmp_xdg)
    db = Database(default_paths().db_path)
    try:
        d = DeviceRepo(db).get_by_name("r1")
        assert d is not None and d.id is not None
        RestoreAttemptsRepo(db).begin(d.id, None, "operator", "plan-hash")
    finally:
        db.close()
    assert main(["device", "remove", "r1", "--yes"]) == 1
    err = capsys.readouterr().err
    assert "disable it instead" in err
    assert "tidemark device disable r1" in err
    assert _get().name == "r1"


def test_device_remove_without_terminal_or_yes_is_refused(
    tmp_xdg: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``input()`` raises EOFError with no stdin. That must be a clean
    refusal, not a traceback, and it must never count as a yes."""
    _seed(tmp_xdg)

    def _no_stdin(_prompt: str = "") -> str:
        raise EOFError

    monkeypatch.setattr(builtins, "input", _no_stdin)
    assert main(["device", "remove", "r1"]) == 1
    assert "--yes" in capsys.readouterr().err
    assert _get().name == "r1"


def test_device_remove_declined_keeps_device(
    tmp_xdg: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_xdg)
    monkeypatch.setattr(builtins, "input", lambda _p="": "n")
    assert main(["device", "remove", "r1"]) == 1
    assert _get().name == "r1"


def test_device_edit_rejects_empty_credential_ref(tmp_xdg: Path) -> None:
    _seed(tmp_xdg)
    assert main(["device", "edit", "r1", "--credential-ref", ""]) == 1
    assert _get().credential_ref == "default"


# ── custom profile / custom command are disabled (3b) ─────────────────────

def test_cli_no_longer_offers_custom_command_flags(tmp_xdg: Path) -> None:
    _seed(tmp_xdg)
    for argv in (
        ["device", "add", "x", "--host", "10.0.0.9", "--profile", "cisco_ios",
         "--custom-command", "reload"],
        ["device", "edit", "r1", "--custom-command", "reload"],
    ):
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 2  # argparse: unrecognised argument


def test_cli_add_with_custom_profile_is_refused(
    tmp_xdg: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(tmp_xdg)
    rc = main(["device", "add", "x", "--host", "10.0.0.9", "--profile", "custom"])
    assert rc == 1
    assert "disabled in v0.1" in capsys.readouterr().err
    db = Database(default_paths().db_path)
    try:
        assert DeviceRepo(db).get_by_name("x") is None
    finally:
        db.close()


def test_cli_edit_to_custom_profile_is_refused(tmp_xdg: Path) -> None:
    _seed(tmp_xdg)
    assert main(["device", "edit", "r1", "--profile", "custom"]) == 1
    assert _get().profile_id == "cisco_ios"


def test_cli_unknown_profile_message_does_not_list_custom(
    tmp_xdg: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(tmp_xdg)
    assert main(["device", "add", "y", "--host", "10.0.0.8", "--profile", "nope"]) == 1
    err = capsys.readouterr().err
    assert "cisco_ios" in err and "'custom'" not in err
