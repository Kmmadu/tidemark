"""systemd user timer files and commands, with systemctl faked."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tidemark.daemon import schedule


class FakeSystemctl:
    def __init__(self, *, fail_on: str | None = None) -> None:
        self.calls: list[list[str]] = []
        self.fail_on = fail_on

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        joined = " ".join(cmd)
        if self.fail_on and self.fail_on in joined:
            return subprocess.CompletedProcess(cmd, 1, "", "boom")
        out = ""
        if "list-timers" in cmd:
            out = "Sun 2026-12-20 02:30:00 WAT 5h left n/a n/a tidemark-backup.timer x\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")


@pytest.mark.parametrize("raw,expected", [("2:30", "02:30"), ("02:30", "02:30"), ("23:59", "23:59"),
                                          (" 0:00 ", "00:00")])
def test_parse_time_ok(raw: str, expected: str) -> None:
    assert schedule.parse_time(raw) == expected


@pytest.mark.parametrize("raw", ["24:00", "12:60", "noon", "1230", "", "12:5"])
def test_parse_time_rejects(raw: str) -> None:
    with pytest.raises(schedule.ScheduleError):
        schedule.parse_time(raw)


def test_unit_text_runs_unattended_backup_of_everything() -> None:
    text = schedule.service_text("/opt/my env/bin/python")
    assert 'ExecStart="/opt/my env/bin/python" -m tidemark.cli.main backup --all --unattended' in text
    assert "Type=oneshot" in text
    timer = schedule.timer_text("02:30")
    assert "OnCalendar=*-*-* 02:30:00" in timer
    assert "Persistent=true" in timer


def test_percent_in_path_is_escaped() -> None:
    assert "100%%" in schedule.service_text("/home/a/100%/python")


def test_install_writes_units_and_enables_timer(tmp_path: Path) -> None:
    fake = FakeSystemctl()
    st = schedule.install("2:30", python="/py", directory=tmp_path, run=fake)
    assert (tmp_path / schedule.SERVICE_FILE).exists()
    assert "02:30" in (tmp_path / schedule.TIMER_FILE).read_text()
    assert ["systemctl", "--user", "daemon-reload"] in fake.calls
    assert ["systemctl", "--user", "enable", "--now", schedule.TIMER_FILE] in fake.calls
    assert st.installed and st.time == "02:30" and st.enabled
    assert st.next_run and "2026-12-20" in st.next_run


def test_install_again_changes_the_time(tmp_path: Path) -> None:
    schedule.install("02:30", python="/py", directory=tmp_path, run=FakeSystemctl())
    st = schedule.install("05:15", python="/py", directory=tmp_path, run=FakeSystemctl())
    assert st.time == "05:15"


def test_install_with_passphrase_file_records_path_not_content(tmp_path: Path) -> None:
    secret = tmp_path / "pass"
    secret.write_text("hunter2-passphrase\n")
    secret.chmod(0o600)
    schedule.install("02:30", passphrase_file=secret, python="/py",
                     directory=tmp_path / "units", run=FakeSystemctl())
    unit = (tmp_path / "units" / schedule.SERVICE_FILE).read_text()
    assert f"TIDEMARK_PASSPHRASE_FILE={secret}" in unit
    assert "hunter2-passphrase" not in unit


def test_install_refuses_loose_passphrase_file(tmp_path: Path) -> None:
    secret = tmp_path / "pass"
    secret.write_text("x\n")
    secret.chmod(0o644)
    with pytest.raises(schedule.ScheduleError, match="chmod 600"):
        schedule.install("02:30", passphrase_file=secret, directory=tmp_path / "u",
                         run=FakeSystemctl())
    assert not (tmp_path / "u" / schedule.TIMER_FILE).exists()


def test_install_reports_systemctl_failure(tmp_path: Path) -> None:
    with pytest.raises(schedule.ScheduleError, match="boom"):
        schedule.install("02:30", python="/py", directory=tmp_path,
                         run=FakeSystemctl(fail_on="enable"))


def test_remove_deletes_units(tmp_path: Path) -> None:
    schedule.install("02:30", python="/py", directory=tmp_path, run=FakeSystemctl())
    fake = FakeSystemctl()
    assert schedule.remove(directory=tmp_path, run=fake) is True
    assert not (tmp_path / schedule.TIMER_FILE).exists()
    assert not (tmp_path / schedule.SERVICE_FILE).exists()
    assert ["systemctl", "--user", "disable", "--now", schedule.TIMER_FILE] in fake.calls
    assert schedule.remove(directory=tmp_path, run=fake) is False


def test_status_when_not_installed(tmp_path: Path) -> None:
    fake = FakeSystemctl()
    assert schedule.status(directory=tmp_path, run=fake) == schedule.ScheduleStatus(False)
    assert fake.calls == []


def test_missing_systemctl_gives_plain_message(tmp_path: Path, monkeypatch) -> None:
    def boom(*_a, **_k):
        raise FileNotFoundError("systemctl")
    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(schedule.ScheduleError, match="systemd"):
        schedule.install("02:30", python="/py", directory=tmp_path)
