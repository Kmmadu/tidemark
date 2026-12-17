"""Demo mode is self-contained, and the wizard's demo behaviour is a flag.

6a replaced a ``custom_command == "DEMO"`` marker (data on the device row)
with an explicit ``demo`` argument. These tests pin the three things that
change implies: the demo owns its own directories, they outlive
``make_context()``, and nothing stored on a device can decide whether a
restore is sent.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from tidemark.core.credentials import CredentialProvider, Credentials  # noqa: E402
from tidemark.core.models import Device  # noqa: E402
from tidemark.core.profiles import ProfileRegistry  # noqa: E402
from tidemark.core.restore import plan_restore  # noqa: E402
from tidemark.gui import demo as demo_mod  # noqa: E402
from tidemark.gui.main_window import MainWindow  # noqa: E402
from tidemark.gui.wizard.restore_wizard import RestoreWizard  # noqa: E402
from tidemark.store.paths import default_paths  # noqa: E402
from tidemark.store.repositories import DeviceRepo, SnapshotRepo  # noqa: E402


def test_demo_never_creates_the_real_data_dirs(tmp_xdg: Path, qtbot) -> None:
    """Opening every page, History included, must not create the real
    ``~/.local/share/tidemark`` tree (here: the tmp XDG one)."""
    real = default_paths()
    ctx = demo_mod.make_context()
    try:
        w = MainWindow(ctx.db, ctx.paths, ctx.runner, demo=True)
        qtbot.addWidget(w)
        for row in range(4):
            w._sidebar.setCurrentRow(row)  # noqa: SLF001
        assert not real.data_dir.exists()
        assert not real.config_dir.exists()
        # and the demo's own tree is where the data actually is
        assert ctx.paths.db_path.exists()
        assert (ctx.paths.configs_git_dir / ".git").exists()
    finally:
        ctx.close()


def test_demo_tree_outlives_make_context_and_is_visible_to_other_threads() -> None:
    """A ``TemporaryDirectory`` dropped on return deletes the tree; worker
    threads open their own SQLite connection and would see an empty file."""
    ctx = demo_mod.make_context()
    try:
        counts: list[int] = []

        def _in_worker() -> None:
            counts.append(len(DeviceRepo(ctx.db).list()))

        t = threading.Thread(target=_in_worker)
        t.start()
        t.join(5)
        assert counts == [3]
    finally:
        ctx.close()
    assert not ctx.paths.data_dir.exists()  # close() really cleans up


def test_no_demo_marker_is_stored_on_devices() -> None:
    ctx = demo_mod.make_context()
    try:
        devices = DeviceRepo(ctx.db).list()
        assert len(devices) == 3
        assert all(d.custom_command is None for d in devices)
    finally:
        ctx.close()


def _wizard_with_plan(ctx, qtbot, *, demo: bool, provider=None, device_edit=None):
    device = DeviceRepo(ctx.db).get_by_name("demo-core")
    assert device is not None and device.id is not None
    if device_edit is not None:
        device_edit(device)
    snap = SnapshotRepo(ctx.db).latest_for_device(device.id)
    assert snap is not None and snap.id is not None
    profile = ProfileRegistry().get(device.profile_id)
    plan = plan_restore(
        device, profile, snap.id, ctx.db, ctx.repo,
        current_text="hostname something-else\n",
    )
    assert plan.status != "no_changes"
    w = RestoreWizard(
        ctx.db, ctx.paths, device, ctx.runner,
        provider=provider, demo=demo,
    )
    qtbot.addWidget(w)
    w._holder["plan"] = plan  # noqa: SLF001
    return w


def test_wizard_in_demo_mode_computes_the_plan_but_sends_nothing(qtbot) -> None:
    ctx = demo_mod.make_context()
    try:
        w = _wizard_with_plan(ctx, qtbot, demo=True)
        w._start_restore()  # noqa: SLF001
        assert "Demo mode" in w._result_label.text()  # noqa: SLF001
        assert w._restore_worker is None  # noqa: SLF001 - no worker, no SSH
    finally:
        ctx.close()


class _NoCredentials(CredentialProvider):
    def get(self, ref: str) -> Credentials | None:
        return None


def test_a_device_command_of_DEMO_does_not_switch_a_real_restore_off(qtbot) -> None:
    """The old marker lived in ``custom_command``. With ``demo=False`` that
    value must mean nothing: the restore proceeds to credential lookup, which
    here finds none and says so, instead of claiming 'Demo mode'."""
    ctx = demo_mod.make_context()
    try:
        def _mark(d: Device) -> None:
            d.custom_command = "DEMO"

        w = _wizard_with_plan(
            ctx, qtbot, demo=False, provider=_NoCredentials(), device_edit=_mark,
        )
        w._start_restore()  # noqa: SLF001
        text = w._result_label.text()  # noqa: SLF001
        assert "Demo mode" not in text
        assert "credential" in text.lower()
    finally:
        ctx.close()
