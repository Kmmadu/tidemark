"""`tidemark restore resolve` CLI."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


def _run(args: list[str], xdg: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(xdg / "config")
    env["XDG_DATA_HOME"] = str(xdg / "data")
    env["XDG_STATE_HOME"] = str(xdg / "state")
    return subprocess.run(
        [sys.executable, "-m", "tidemark.cli.main", *args],
        capture_output=True, text=True, env=env,
    )


@pytest.fixture
def xdg(tmp_path: Path) -> Path:
    return tmp_path


def test_resolve_requires_note(xdg: Path) -> None:
    """argparse rejects a missing --note with exit 2."""
    r = _run(["restore", "resolve", "1"], xdg)
    assert r.returncode == 2
