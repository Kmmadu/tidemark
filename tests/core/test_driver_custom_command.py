"""The ``custom`` profile is disabled in v0.1 (3b).

It used to run ``device.custom_command`` on the device: a user-typed command
with no validation. These tests pin the replacement: the driver will not be
built for it, nothing on the device row can change a vendor profile's
commands, and no connection is opened in any of these cases.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from tidemark.core import driver as driver_mod
from tidemark.core.credentials import Credentials
from tidemark.core.driver import Driver, DriverError
from tidemark.core.engine import AUTH_OK, AuthFailureTracker, run_backup
from tidemark.core.models import Device, RunStatus, VendorProfile
from tidemark.core.profiles import DISABLED_PROFILES, ProfileRegistry


def _device(**overrides) -> Device:
    defaults = dict(
        name="dev", host="10.0.0.1", port=22,
        profile_id="custom", credential_ref="default",
    )
    defaults.update(overrides)
    return Device(**defaults)


def _profile(**overrides) -> VendorProfile:
    defaults = dict(
        id="custom",
        display_name="Custom",
        netmiko_device_type="generic",
        fetch_commands=["show running-config"],
        pre_commands=[],
        invalid_patterns=[],
        min_length=1,
    )
    defaults.update(overrides)
    return VendorProfile(**defaults)


def test_custom_is_the_disabled_profile() -> None:
    assert frozenset({"custom"}) == DISABLED_PROFILES
    # still shipped (existing rows must resolve), but never selectable
    assert "custom" in ProfileRegistry().ids()
    assert "custom" not in ProfileRegistry().selectable_ids()


def test_driver_refuses_the_custom_profile_and_never_connects() -> None:
    with patch.object(driver_mod, "ConnectHandler") as connect:
        with pytest.raises(DriverError, match="disabled in v0.1"):
            Driver(
                _device(custom_command="reload"), _profile(), Credentials("u", "p")
            )
        connect.assert_not_called()


def test_run_backup_refuses_custom_before_any_contact_and_releases_the_ticket() -> None:
    tracker = AuthFailureTracker()
    ticket = tracker.begin("default")
    assert ticket.is_probe
    with patch.object(driver_mod, "ConnectHandler") as connect:
        result = run_backup(
            _device(custom_command="reload"), _profile(), Credentials("u", "p"),
            retries=0, auth_ticket=ticket,
        )
        connect.assert_not_called()
    assert result.status is RunStatus.FAILED
    assert result.error is not None and "disabled in v0.1" in result.error
    # Nothing was learned about the credential, so the probe is released and
    # the next device on this ref is not left waiting for it.
    assert not tracker.is_probing("default")
    assert not tracker.is_proven("default")
    nxt = tracker.begin("default")
    assert nxt.proceed
    nxt.finish(AUTH_OK)


def test_a_vendor_profile_ignores_a_stray_custom_command() -> None:
    """A vendor profile's fetch command is part of its contract. A legacy
    ``custom_command`` left on the row must not replace it."""
    fake = MagicMock()
    fake.send_command.return_value = "hostname r1\n" * 20
    with patch("tidemark.core.driver.ConnectHandler", return_value=fake):
        Driver(
            _device(profile_id="cisco_ios", custom_command="reload"),
            _profile(id="cisco_ios", fetch_commands=["show running-config"]),
            Credentials("u", "p"),
        ).fetch()
    fake.send_command.assert_called_once_with("show running-config", read_timeout=60)
