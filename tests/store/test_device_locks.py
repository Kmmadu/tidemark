"""device_lock serialises concurrent operations on the same device."""

from __future__ import annotations

from pathlib import Path

import pytest

from tidemark.store.locks import DeviceLockedError, device_lock


def test_same_device_second_lock_raises(tmp_path: Path) -> None:
    state = tmp_path / "state"
    with device_lock(state, "core-sw-01"):
        with pytest.raises(DeviceLockedError):
            with device_lock(state, "core-sw-01"):
                pass


def test_different_devices_can_lock(tmp_path: Path) -> None:
    state = tmp_path / "state"
    with device_lock(state, "core-sw-01"):
        with device_lock(state, "edge-rtr-02"):
            pass


def test_lock_released_on_exit(tmp_path: Path) -> None:
    state = tmp_path / "state"
    with device_lock(state, "core-sw-01"):
        pass
    # Reacquire succeeds.
    with device_lock(state, "core-sw-01"):
        pass


def test_lock_creates_locks_dir(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    assert not (state / "locks").exists()
    with device_lock(state, "core-sw-01"):
        assert (state / "locks").exists()
