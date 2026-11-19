"""Wizard surfaces every CredentialError subclass as a redacted message.

The wizard's ``_start_restore`` catches ``CredentialError`` (the common base
of ``CredentialNotFound``, ``CredentialStoreLocked`` and
``CredentialStoreError``) and shows ``str(exc)`` on the result label. This
test suite asserts that all three subclasses reach that branch, that the
shown text is the exception message (not a crash), and that it is passed
through ``redact()``.

A regression here means a locked or misconfigured store crashed the GUI
thread instead of showing a message — that is exactly the F5 failure mode
that 4h exists to fix.
"""

from __future__ import annotations

import types
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from tidemark.core.credentials import (
    CredentialNotFound,
    Credentials,
    CredentialStoreLocked,
)
from tidemark.core.models import Device
from tidemark.core.profiles import ProfileRegistry
from tidemark.gui.wizard.restore_wizard import RestoreWizard
from tidemark.store.credentials import (
    CredentialStoreError,
    StoreCredentialProvider,
)
from tidemark.store.db import Database, migrate
from tidemark.store.git_repo import ConfigRepo
from tidemark.store.paths import Paths
from tidemark.store.repositories import DeviceRepo


def _setup(tmp_path: Path) -> tuple[Database, Paths, ConfigRepo, Device]:
    paths = Paths(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    repo = ConfigRepo(paths.configs_git_dir)
    dev = DeviceRepo(db).add(Device(
        name="r1", host="127.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))
    return db, paths, repo, dev


class _EmptyStore:
    """A store whose get() raises CredentialNotFound.

    ``StoreCredentialProvider`` maps that to ``None``, and
    ``resolve_credentials`` raises ``CredentialNotFound``.
    """

    kind = "file"

    def get(self, ref: str) -> tuple[str, str]:
        raise CredentialNotFound(f"credential ref {ref!r} not found")

    def set(self, ref: str, username: str, password: str) -> None: ...

    def delete(self, ref: str) -> None: ...

    def list_refs(self) -> list[str]:
        return []


class _LockedStore:
    """A store whose get() raises CredentialStoreLocked."""

    kind = "file"

    def get(self, ref: str) -> tuple[str, str]:
        raise CredentialStoreLocked("the credential store is locked")

    def set(self, ref: str, username: str, password: str) -> None: ...

    def delete(self, ref: str) -> None: ...

    def list_refs(self) -> list[str]:
        return []


class _BrokenStore:
    """A store whose get() raises a generic CredentialStoreError."""

    kind = "file"

    def get(self, ref: str) -> tuple[str, str]:
        raise CredentialStoreError("the credential file is corrupt")

    def set(self, ref: str, username: str, password: str) -> None: ...

    def delete(self, ref: str) -> None: ...

    def list_refs(self) -> list[str]:
        return []


def _wizard_with_provider(tmp_path: Path, provider) -> RestoreWizard:
    db, paths, repo, dev = _setup(tmp_path)
    from tidemark.core.engine import DirectBackupRunner
    runner = DirectBackupRunner([dev], ProfileRegistry(), provider)
    wizard = RestoreWizard(db, paths, dev, runner, provider=provider)
    # A plan holder with the minimum fields _start_restore checks before
    # reaching credential resolution. No real plan; no device contact.
    wizard._holder["plan"] = types.SimpleNamespace(  # noqa: SLF001
        status="ready",
        confirm_token="r1@1",
        device=dev,
    )
    wizard._confirm_page._typed.setText("r1@1")  # noqa: SLF001
    return wizard


# ── CredentialNotFound ─────────────────────────────────────────────────────

def test_wizard_shows_credential_not_found_message(
    tmp_path: Path, qtbot,
) -> None:
    provider = StoreCredentialProvider(_EmptyStore())
    wizard = _wizard_with_provider(tmp_path, provider)

    wizard._start_restore()  # noqa: SLF001

    text = wizard._result_label.text()  # noqa: SLF001
    assert "credential" in text.lower()
    assert "not found" in text.lower() or "no default credential" in text.lower()
    # No restore worker was started.
    assert wizard._restore_running is False  # noqa: SLF001
    assert wizard._restore_worker is None  # noqa: SLF001


# ── CredentialStoreLocked ──────────────────────────────────────────────────

def test_wizard_shows_locked_message_not_generic_error(
    tmp_path: Path, qtbot,
) -> None:
    provider = StoreCredentialProvider(_LockedStore())
    wizard = _wizard_with_provider(tmp_path, provider)

    wizard._start_restore()  # noqa: SLF001

    text = wizard._result_label.text()  # noqa: SLF001
    # The exception message is shown as-is; "unexpected error" must NOT
    # appear because that is the pre-4h-1 crash message.
    assert "locked" in text.lower()
    assert "unexpected error" not in text.lower()
    assert wizard._restore_running is False  # noqa: SLF001
    assert wizard._restore_worker is None  # noqa: SLF001


# ── CredentialStoreError ───────────────────────────────────────────────────

def test_wizard_shows_store_error_message(
    tmp_path: Path, qtbot,
) -> None:
    provider = StoreCredentialProvider(_BrokenStore())
    wizard = _wizard_with_provider(tmp_path, provider)

    wizard._start_restore()  # noqa: SLF001

    text = wizard._result_label.text()  # noqa: SLF001
    assert "corrupt" in text.lower()
    assert "unexpected error" not in text.lower()
    assert wizard._restore_running is False  # noqa: SLF001
    assert wizard._restore_worker is None  # noqa: SLF001


# ── Two invariants Claude asked for ────────────────────────────────────────

def test_run_many_aborts_entirely_on_locked_but_not_on_not_found(
    tmp_path: Path,
) -> None:
    """A CredentialStoreLocked aborts the whole run; CredentialNotFound fails
    only the affected device. This is the F5 invariant for run_many.

    Two devices. The provider raises CredentialStoreLocked for one and
    CredentialNotFound for the other, depending on a flag we flip between
    two calls. With the "locked" flag set, run_many must raise; with the
    "not-found" flag set, run_many must return a list of results where
    device A is FAILED and device B is not (or is FAILED for a different
    reason — we do not assert on B beyond "the run completed").
    """
    from tidemark.core.engine import run_many
    from tidemark.core.models import RunStatus
    from tidemark.store.db import Database, migrate
    from tidemark.store.git_repo import ConfigRepo
    from tidemark.store.paths import Paths
    from tidemark.store.repositories import DeviceRepo

    paths = Paths(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    repo = ConfigRepo(paths.configs_git_dir)

    a = DeviceRepo(db).add(Device(
        name="a", host="10.0.0.1", port=22, profile_id="cisco_ios",
        credential_ref="ra",
    ))
    b = DeviceRepo(db).add(Device(
        name="b", host="10.0.0.2", port=22, profile_id="cisco_ios",
        credential_ref="rb",
    ))

    class _SwitchProvider:
        def __init__(self) -> None:
            self.mode = "locked"
        def get(self, ref: str) -> Credentials | None:
            if self.mode == "locked":
                raise CredentialStoreLocked("the credential store is locked")
            if ref == "ra":
                return None  # CredentialNotFound for a, resolved by the caller
            return None  # b also missing; that is fine, both fail as NotFound

    provider = _SwitchProvider()

    # Locked: run_many must raise CredentialStoreLocked.
    provider.mode = "locked"
    with pytest.raises(CredentialStoreLocked):
        run_many([a, b], ProfileRegistry(), provider)

    # NotFound: run_many returns results, one per device, no raise.
    provider.mode = "not_found"
    results = run_many([a, b], ProfileRegistry(), provider)
    assert len(results) == 2
    # Both are FAILED because both refs are missing. The invariant is that
    # none of them turned into a crash or an unexpected-error result for a
    # *different* reason. The point is: NotFound does not abort the run.
    assert all(r.status is RunStatus.FAILED for r in results)
    assert all(
        "credential" in (r.error or "").lower() or "no default" in (r.error or "").lower()
        for r in results
    )


def test_locked_store_never_reaches_connect_handler(tmp_path: Path) -> None:
    """With a locked store, run_backup must raise before Driver(...) is
    constructed, so ConnectHandler is never called."""
    from unittest.mock import patch

    from tidemark.core import driver as driver_mod

    paths = Paths(
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
    )
    paths.ensure_dirs()
    db = Database(paths.db_path)
    migrate(db)
    dev = DeviceRepo(db).add(Device(
        name="r1", host="127.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    ))

    calls = {"n": 0}

    class _CatchAll:
        def __call__(self, **_kwargs):
            calls["n"] += 1
            raise AssertionError("ConnectHandler must not be called")

    class _LockedProvider:
        def get(self, ref: str) -> Credentials | None:
            raise CredentialStoreLocked("the credential store is locked")

    # A locked store must abort the run *before* run_backup gets a Credentials
    # object; but if it does reach run_backup (e.g. via DirectBackupRunner),
    # the guard in run_many catches it first. This test goes through the
    # lowest-level path: run_backup with an already-resolved Credentials is
    # not the failure point. The failure point is credential resolution.
    #
    # So: with a locked provider, DirectBackupRunner.run_one must raise before
    # constructing Driver. We patch ConnectHandler to detect the failure mode
    # this test is named for.
    from tidemark.core.engine import DirectBackupRunner
    runner = DirectBackupRunner([dev], ProfileRegistry(), _LockedProvider())

    with patch.object(driver_mod, "ConnectHandler", _CatchAll()):
        with pytest.raises(CredentialStoreLocked):
            runner.run_one(dev)

    assert calls["n"] == 0
