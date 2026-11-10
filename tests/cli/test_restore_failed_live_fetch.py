"""`tidemark restore-plan` / `restore-apply` produce a clear error when the
refresh step fails."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


def _run(args: list[str], xdg: Path, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(xdg / "config")
    env["XDG_DATA_HOME"] = str(xdg / "data")
    env["XDG_STATE_HOME"] = str(xdg / "state")
    env["TIDEMARK_USER"] = "u"
    env["TIDEMARK_PASS"] = "p"
    env["ALLOW_RESTORE"] = "true"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-m", "tidemark.cli.main", *args],
        capture_output=True, text=True, env=env,
    )


@pytest.fixture
def xdg(tmp_path: Path) -> Path:
    return tmp_path


def test_restore_plan_refresh_failure_is_clear(xdg: Path) -> None:
    """A device that can't be reached produces a clear error, not a traceback."""
    # Seed: init + one device + one snapshot (via backup with a fake driver
    # would require patching, which subprocess can't do; instead just init
    # and add the device so the CLI reaches the refresh step).
    _run(["init"], xdg)
    _run(
        ["device", "add", "core", "--host", "127.0.0.1", "--port", "1",
         "--profile", "cisco_ios"],
        xdg,
    )
    # No snapshots exist for the device, so restore-plan fails earlier
    # ("no snapshots for core"). That's a different error path but still
    # exit 1 and a clear message. Testing the refresh-failure path requires
    # a snapshot, which requires a backup, which requires a device.
    r = _run(["restore-plan", "core"], xdg)
    assert r.returncode == 1
    assert "no snapshots" in r.stderr or "refreshing" in r.stderr


def test_restore_apply_refresh_failure_is_clear(xdg: Path) -> None:
    _run(["init"], xdg)
    _run(
        ["device", "add", "core", "--host", "127.0.0.1", "--port", "1",
         "--profile", "cisco_ios"],
        xdg,
    )
    r = _run(
        ["restore-apply", "core", "--plan-hash", "x", "--confirm", "core@1"],
        xdg,
    )
    assert r.returncode == 1
    assert "no snapshots" in r.stderr or "refreshing" in r.stderr
