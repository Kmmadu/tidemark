"""`backup --use-env-credentials` uses env credentials, default uses store."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


def _env(
    xdg: Path, passfile: Path, extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(xdg / "config")
    env["XDG_DATA_HOME"] = str(xdg / "data")
    env["XDG_STATE_HOME"] = str(xdg / "state")
    env["TIDEMARK_CREDENTIAL_STORE"] = "file"
    env["TIDEMARK_PASSPHRASE_FILE"] = str(passfile)
    for k in ("TIDEMARK_USER", "TIDEMARK_PASS"):
        env.pop(k, None)
    if extra:
        env.update(extra)
    return env


def _run(
    args: list[str],
    env: dict[str, str],
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    kwargs: dict = dict(
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    if stdin is not None:
        kwargs["input"] = stdin
    else:
        # Do NOT inherit the parent's stdin: a getpass prompt in the child
        # would otherwise hang waiting for the terminal.
        kwargs["stdin"] = subprocess.DEVNULL
    return subprocess.run(
        [sys.executable, "-m", "tidemark.cli.main", *args],
        **kwargs,
    )


@pytest.fixture
def xdg(tmp_path: Path) -> Path:
    return tmp_path


@pytest.fixture
def passfile(tmp_path: Path) -> Path:
    p = tmp_path / "pass.txt"
    p.write_text("test-passphrase\n", encoding="utf-8")
    p.chmod(0o600)
    return p


def test_backup_with_missing_ref_fails(xdg: Path, passfile: Path) -> None:
    """No store entry for the device's ref → FAILED with a clear message.

    The store's own ``get`` returns ``(username, password)``; the provider
    resolution path lives at ``resolve_credentials`` and produces the
    "no default credential configured" message. That is what reaches stdout.
    """
    env = _env(xdg, passfile)
    _run(["init"], env)
    _run(["device", "add", "core", "--host", "127.0.0.1", "--port", "1",
          "--profile", "cisco_ios"], env)
    # No credentials set. `backup` should fail at resolve_credentials,
    # before any network work.
    r = _run(["backup", "--device", "core"], env)
    assert r.returncode == 1
    assert "no default credential configured" in r.stdout


def test_backup_with_use_env_credentials_bypasses_store(
    xdg: Path, passfile: Path,
) -> None:
    """With --use-env-credentials, the CLI reads from TIDEMARK_USER/PASS."""
    env = _env(
        xdg, passfile,
        extra={"TIDEMARK_USER": "envuser", "TIDEMARK_PASS": "envpass"},
    )
    _run(["init"], env)
    _run(["device", "add", "core", "--host", "127.0.0.1", "--port", "1",
          "--profile", "cisco_ios"], env)

    r = _run(["backup", "--device", "core", "--use-env-credentials"], env)
    # The device is unreachable, so the run fails — but the credentials
    # path was the env path, not the store path. The distinction is the
    # error: env path reaches the network attempt, store path would have
    # failed with "no default credential configured".
    assert r.returncode == 1
    assert "no default credential configured" not in r.stdout
