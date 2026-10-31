"""Custom command override for the `custom` profile."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from tidemark.core.credentials import Credentials
from tidemark.core.driver import Driver
from tidemark.core.models import Device, VendorProfile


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
        fetch_commands=["show running-config"],  # profile default
        pre_commands=[],
        invalid_patterns=[],
        min_length=1,
    )
    defaults.update(overrides)
    return VendorProfile(**defaults)


def test_custom_command_overrides_profile_for_custom_profile() -> None:
    fake = MagicMock()
    fake.send_command.return_value = "custom output"
    with patch("tidemark.core.driver.ConnectHandler", return_value=fake):
        Driver(
            _device(custom_command="show my config"),
            _profile(),
            Credentials("u", "p"),
        ).fetch()
    fake.send_command.assert_called_once_with("show my config", read_timeout=60)


def test_empty_custom_command_falls_back_to_profile() -> None:
    fake = MagicMock()
    fake.send_command.return_value = "profile output"
    with patch("tidemark.core.driver.ConnectHandler", return_value=fake):
        Driver(
            _device(custom_command=None),
            _profile(),
            Credentials("u", "p"),
        ).fetch()
    fake.send_command.assert_called_once_with("show running-config", read_timeout=60)


def test_custom_command_ignored_for_non_custom_profile() -> None:
    """A vendor profile's fetch command is part of its contract; a stray
    device.custom_command must not override it."""
    fake = MagicMock()
    fake.send_command.return_value = "hostname r1\n" * 20
    with patch("tidemark.core.driver.ConnectHandler", return_value=fake):
        Driver(
            _device(
                profile_id="cisco_ios",
                custom_command="show my config",  # ignored
            ),
            _profile(id="cisco_ios", fetch_commands=["show running-config"]),
            Credentials("u", "p"),
        ).fetch()
    fake.send_command.assert_called_once_with("show running-config", read_timeout=60)
