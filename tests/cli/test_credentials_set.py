"""`tidemark credentials set|list|delete|check` via subprocess.

Uses the file backend with a TIDEMARK_PASSPHRASE_FILE so the tests are
deterministic and don't touch the real keyring.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


def _env(xdg: Path, passfile: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["XDG_CONFIG_HOME"] = str(xdg / "config")
    env["XDG_DATA_HOME"] = str(xdg / "data")
    env["XDG_STATE_HOME"] = str(xdg / "state")
    env["TIDEMARK_CREDENTIAL_STORE"] = "file"
    env["TIDEMARK_PASSPHRASE_FILE"] = str(passfile)
    env.pop("TIDEMARK_USER", None)
    env.pop("TIDEMARK_PASS", None)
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


def test_set_list_delete_check(xdg: Path, passfile: Path) -> None:
    env = _env(xdg, passfile)

    # init
    r = _run(["init"], env)
    assert r.returncode == 0, r.stderr

    # add a device that references "default"
    r = _run(
        ["device", "add", "core", "--host", "10.0.0.1",
         "--profile", "cisco_ios"],
        env,
    )
    assert r.returncode == 0, r.stderr

    # set default
    r = _run(["credentials", "set", "default", "--username", "alice"],
             env, stdin="hunter2\nhunter2\n")
    assert r.returncode == 0, r.stderr
    assert "set ref 'default'" in r.stdout

    # list shows the ref
    r = _run(["credentials", "list"], env)
    assert r.returncode == 0, r.stderr
    assert "default" in r.stdout

    # check reports ok
    r = _run(["credentials", "check"], env)
    assert r.returncode == 0, r.stderr
    assert "core: default (ok)" in r.stdout

    # add a second ref not referenced by any device
    r = _run(["credentials", "set", "spare", "--username", "bob"],
             env, stdin="pw\npw\n")
    assert r.returncode == 0, r.stderr

    # delete the spare
    r = _run(["credentials", "delete", "spare"], env)
    assert r.returncode == 0, r.stderr
    r = _run(["credentials", "list"], env)
    assert "spare" not in r.stdout


def test_delete_refuses_when_device_still_references(
    xdg: Path, passfile: Path
) -> None:
    env = _env(xdg, passfile)
    _run(["init"], env)
    _run(["device", "add", "core", "--host", "10.0.0.1",
          "--profile", "cisco_ios"], env)
    _run(["credentials", "set", "default", "--username", "alice"],
         env, stdin="pw\npw\n")

    r = _run(["credentials", "delete", "default"], env)
    assert r.returncode == 1
    assert "still referenced" in r.stderr


def test_set_password_mismatch_rejected(xdg: Path, passfile: Path) -> None:
    env = _env(xdg, passfile)
    _run(["init"], env)
    r = _run(["credentials", "set", "r1", "--username", "u"],
             env, stdin="pw1\npw2\n")
    assert r.returncode == 1
    assert "do not match" in r.stderr
