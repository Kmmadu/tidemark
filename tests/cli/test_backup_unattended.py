"""`backup --all --unattended`: never prompts, never reads a plain-text passphrase."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


def _env(root: Path, passfile: Path | None) -> dict[str, str]:
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(root / "config")
    env["XDG_DATA_HOME"] = str(root / "data")
    env["XDG_STATE_HOME"] = str(root / "state")
    env["TIDEMARK_CREDENTIAL_STORE"] = "file"
    for k in ("TIDEMARK_USER", "TIDEMARK_PASS", "TIDEMARK_PASSPHRASE",
              "TIDEMARK_PASSPHRASE_FILE"):
        env.pop(k, None)
    if passfile is not None:
        env["TIDEMARK_PASSPHRASE_FILE"] = str(passfile)
    return env


def _run(
    args: list[str], env: dict[str, str], stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    kwargs: dict = dict(capture_output=True, text=True, env=env, timeout=60)
    if stdin is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = stdin
    return subprocess.run([sys.executable, "-m", "tidemark.cli.main", *args], **kwargs)


@pytest.fixture
def passfile(tmp_path: Path) -> Path:
    p = tmp_path / "pass.txt"
    p.write_text("test-passphrase\n", encoding="utf-8")
    p.chmod(0o600)
    return p


def _setup(root: Path, passfile: Path) -> None:
    env = _env(root, passfile)
    assert _run(["init"], env).returncode == 0
    r = _run(["device", "add", "core", "--host", "127.0.0.1", "--port", "1",
              "--profile", "cisco_ios"], env)
    assert r.returncode == 0, r.stderr
    r = _run(["credentials", "set", "default", "--username", "lab"],
             env, stdin="throwaway\nthrowaway\n")
    assert r.returncode == 0, r.stderr


def test_unattended_refuses_file_store_without_passphrase_file(
    tmp_path: Path, passfile: Path,
) -> None:
    _setup(tmp_path, passfile)
    env = _env(tmp_path, None)
    env["TIDEMARK_PASSPHRASE"] = "plain-text-passphrase"  # must be ignored
    r = _run(["backup", "--all", "--unattended"], env)
    assert r.returncode == 1
    assert "unattended runs cannot unlock the encrypted credential file" in r.stderr
    assert "plain-text-passphrase" not in r.stdout + r.stderr


def test_unattended_with_passphrase_file_runs_and_reports_failure(
    tmp_path: Path, passfile: Path,
) -> None:
    _setup(tmp_path, passfile)
    r = _run(["backup", "--all", "--unattended"], _env(tmp_path, passfile))
    assert r.returncode == 1  # 127.0.0.1:1 refuses the connection
    assert "(unattended)" in r.stdout
    assert "[FAILED]" in r.stdout
    assert "no default credential configured" not in r.stdout
    assert "done: 0 OK, 0 UNCHANGED, 1 FAILED" in r.stdout
    assert "throwaway" not in r.stdout + r.stderr


def test_unattended_bad_passphrase_file_permissions_fail_cleanly(
    tmp_path: Path, passfile: Path,
) -> None:
    _setup(tmp_path, passfile)
    loose = tmp_path / "loose.txt"
    loose.write_text("test-passphrase\n", encoding="utf-8")
    loose.chmod(0o644)
    r = _run(["backup", "--all", "--unattended"], _env(tmp_path, loose))
    assert r.returncode == 1
    assert "Traceback" not in r.stdout + r.stderr
    assert "must be 0600" in r.stdout + r.stderr


def test_unattended_without_devices_exits_nonzero(
    tmp_path: Path, passfile: Path,
) -> None:
    env = _env(tmp_path, passfile)
    assert _run(["init"], env).returncode == 0
    r = _run(["backup", "--all", "--unattended"], env)
    assert r.returncode == 1
    assert "no enabled devices" in r.stderr
