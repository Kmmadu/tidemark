"""Shared fixtures for M1 tests."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def tmp_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point XDG dirs at a temp tree so tests never touch the real one."""
    config = tmp_path / "config"
    data = tmp_path / "data"
    state = tmp_path / "state"
    for d in (config, data, state):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    yield tmp_path


@pytest.fixture
def clear_credential_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("TIDEMARK_USER", "TIDEMARK_PASS"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def fake_connect_handler() -> Iterator[type]:
    """A fake ``ConnectHandler`` class. Set instance return values via ``.outputs``."""
    MagicMock(name="ConnectHandler")  # kept as a marker for future use

    class Fake:
        outputs: dict[str, str] = {}

        def __init__(self, **kwargs) -> None:
            self.kwargs = kwargs

        def send_command(self, command: str, **_: object) -> str:
            return self.outputs.get(command, "")

        def enable(self) -> None:
            return None

        def disconnect(self) -> None:
            return None

    yield Fake


@pytest.fixture
def in_memory_keyring() -> Iterator[None]:
    """Install an in-memory ``keyring`` backend for the duration of a test.

    The class name must NOT contain ``fail`` or ``null``: ``probe_keyring``
    rejects those names as unusable. ``MemoryKeyring`` is safe.

    Restores the previous backend afterwards, including when the test raises.
    """
    import keyring
    from keyring.backend import KeyringBackend

    class MemoryKeyring(KeyringBackend):
        priority = 1  # type: ignore[assignment]

        def __init__(self) -> None:
            self._store: dict[tuple[str, str], str] = {}

        def get_password(self, service: str, username: str) -> str | None:
            return self._store.get((service, username))

        def set_password(self, service: str, username: str, password: str) -> None:
            self._store[(service, username)] = password

        def delete_password(self, service: str, username: str) -> None:
            if (service, username) not in self._store:
                raise keyring.errors.PasswordDeleteError(
                    f"no such entry {service!r}/{username!r}"
                )
            del self._store[(service, username)]

    previous = keyring.get_keyring()
    keyring.set_keyring(MemoryKeyring())
    try:
        yield
    finally:
        keyring.set_keyring(previous)
