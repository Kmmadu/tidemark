"""Desktop alerts: text, switch, sending, and the unattended backup command."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tidemark.daemon import notify
from tidemark.store.db import Database, migrate
from tidemark.store.paths import default_paths


def test_summary_for_one_failure() -> None:
    title, body = notify.summarise_failures([("chr-lab", "timeout connecting to 192.168.122.12")])
    assert title == "Tidemark: 1 backup failed"
    assert "chr-lab: timeout connecting to 192.168.122.12" in body
    assert "History" in body


def test_summary_lists_three_names_then_counts_the_rest() -> None:
    failures = [(f"r{i}", "down") for i in range(1, 6)]
    title, body = notify.summarise_failures(failures)
    assert title == "Tidemark: 5 backups failed"
    assert "r3: down" in body and "r4" not in body
    assert "and 2 more" in body


def test_summary_hides_secrets_and_shortens_long_reasons() -> None:
    _, body = notify.summarise_failures(
        [("edge", "login failed password=hunter2 " + "x" * 300)]
    )
    assert "hunter2" not in body
    assert max(len(line) for line in body.splitlines()) < 140


def test_send_builds_a_safe_command() -> None:
    seen: list[list[str]] = []

    def fake_run(cmd: list[str]):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    ok = notify.send_desktop("--title", "body", run=fake_run, which=lambda _n: "/usr/bin/notify-send")
    assert ok
    cmd = seen[0]
    assert cmd[0] == "/usr/bin/notify-send"
    assert cmd[cmd.index("--") + 1:] == ["--title", "body"]  # never read as options


def test_send_without_notify_send_returns_false() -> None:
    assert notify.send_desktop("t", "b", which=lambda _n: None) is False


def test_send_reports_a_rejected_notification() -> None:
    def fake_run(cmd: list[str]):
        return subprocess.CompletedProcess(cmd, 1, "", "no bus")

    assert notify.send_desktop("t", "b", run=fake_run, which=lambda _n: "/x") is False


def test_alert_switch_defaults_on_and_persists(tmp_path: Path) -> None:
    db = Database(tmp_path / "t.db")
    migrate(db)
    assert notify.alerts_enabled(db) is True
    notify.set_alerts_enabled(db, False)
    assert notify.alerts_enabled(db) is False
    notify.set_alerts_enabled(db, True)
    assert notify.alerts_enabled(db) is True


# ── The command, end to end, with a pretend notify-send ───────────────────

@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "notified.txt"
    script = bin_dir / "notify-send"
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{log}"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    passfile = tmp_path / "pass.txt"
    passfile.write_text("test-passphrase\n")
    passfile.chmod(0o600)
    env = os.environ.copy()
    env.update(
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        XDG_DATA_HOME=str(tmp_path / "data"),
        XDG_STATE_HOME=str(tmp_path / "state"),
        TIDEMARK_CREDENTIAL_STORE="file",
        TIDEMARK_PASSPHRASE_FILE=str(passfile),
        PATH=f"{bin_dir}{os.pathsep}{env['PATH']}",
    )
    for k in ("TIDEMARK_USER", "TIDEMARK_PASS", "TIDEMARK_PASSPHRASE"):
        env.pop(k, None)

    def run(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        kwargs: dict = dict(capture_output=True, text=True, env=env, timeout=60)
        if stdin is None:
            kwargs["stdin"] = subprocess.DEVNULL
        else:
            kwargs["input"] = stdin
        return subprocess.run([sys.executable, "-m", "tidemark.cli.main", *args], **kwargs)

    assert run("init").returncode == 0
    assert run("device", "add", "core", "--host", "127.0.0.1", "--port", "1",
               "--profile", "cisco_ios").returncode == 0
    assert run("credentials", "set", "default", "--username", "lab",
               stdin="throwaway\nthrowaway\n").returncode == 0
    for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(key, env[key])
    return {"run": run, "log": log}


def test_unattended_failure_sends_a_notification(lab: dict) -> None:
    r = lab["run"]("backup", "--all", "--unattended")
    assert r.returncode == 1
    text = lab["log"].read_text()
    assert "Tidemark: 1 backup failed" in text
    assert "core:" in text
    assert "throwaway" not in text


def test_manual_backup_does_not_notify(lab: dict) -> None:
    r = lab["run"]("backup", "--all")
    assert r.returncode == 1
    assert not lab["log"].exists()


def test_alerts_off_means_no_notification(lab: dict) -> None:
    db = Database(default_paths().db_path)
    migrate(db)
    notify.set_alerts_enabled(db, False)
    db.close()
    r = lab["run"]("backup", "--all", "--unattended")
    assert r.returncode == 1
    assert not lab["log"].exists()


def test_unattended_run_that_cannot_start_notifies(lab: dict, tmp_path: Path) -> None:
    # File store, no passphrase file: the run cannot unlock credentials.
    r = subprocess.run(
        [sys.executable, "-m", "tidemark.cli.main", "backup", "--all", "--unattended"],
        capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
        env={k: v for k, v in os.environ.items() if k != "TIDEMARK_PASSPHRASE_FILE"}
        | {"TIDEMARK_CREDENTIAL_STORE": "file",
           "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}"},
    )
    assert r.returncode == 1
    text = lab["log"].read_text()
    assert "Tidemark: 1 backup failed" in text
    assert "all devices" in text and "could not start" in text


def test_sound_switch_defaults_on_and_persists(tmp_path: Path) -> None:
    db = Database(tmp_path / "s.db")
    migrate(db)
    assert notify.sound_enabled(db) is True
    notify.set_sound_enabled(db, False)
    assert notify.sound_enabled(db) is False


def _present(*names: str):
    return lambda n: f"/usr/bin/{n}" if n in names else None


def test_play_sound_prefers_the_sound_theme_player(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def ok(cmd: list[str]):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    sound = tmp_path / "w.oga"
    sound.write_bytes(b"x")
    assert notify.play_sound(run=ok, which=_present("canberra-gtk-play", "paplay"),
                             sound_file=str(sound)) is True
    assert len(seen) == 1 and seen[0][0].endswith("canberra-gtk-play")


def test_play_sound_falls_back_to_paplay(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def fail_first(cmd: list[str]):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 1 if "canberra" in cmd[0] else 0, "", "")

    sound = tmp_path / "w.oga"
    sound.write_bytes(b"x")
    assert notify.play_sound(run=fail_first, which=_present("canberra-gtk-play", "paplay"),
                             sound_file=str(sound)) is True
    assert seen[-1] == ["/usr/bin/paplay", str(sound)]


def test_play_sound_with_no_player_returns_false(tmp_path: Path) -> None:
    assert notify.play_sound(which=_present(), sound_file=str(tmp_path / "none")) is False


def test_unattended_failure_also_plays_the_sound(lab: dict, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    played = tmp_path / "played.txt"
    player = bin_dir / "canberra-gtk-play"
    player.write_text(f'#!/bin/sh\necho "$@" >> "{played}"\n')
    player.chmod(player.stat().st_mode | stat.S_IXUSR)
    r = lab["run"]("backup", "--all", "--unattended")
    assert r.returncode == 1
    assert "--id=dialog-warning" in played.read_text()


def test_sound_off_stays_silent(lab: dict, tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    played = tmp_path / "played.txt"
    player = bin_dir / "canberra-gtk-play"
    player.write_text(f'#!/bin/sh\necho "$@" >> "{played}"\n')
    player.chmod(player.stat().st_mode | stat.S_IXUSR)
    db = Database(default_paths().db_path)
    migrate(db)
    notify.set_sound_enabled(db, False)
    db.close()
    lab["run"]("backup", "--all", "--unattended")
    assert not played.exists()
    assert lab["log"].exists()  # the notification itself still went out
