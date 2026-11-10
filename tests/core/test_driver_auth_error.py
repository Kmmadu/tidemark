"""Driver._connect maps authentication failures to DriverAuthError."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from netmiko.exceptions import (
    NetmikoAuthenticationException,
    NetmikoBaseException,
    NetmikoTimeoutException,
)

from tidemark.core.credentials import Credentials
from tidemark.core.driver import Driver, DriverAuthError, DriverError
from tidemark.core.models import Device, VendorProfile


def _device() -> Device:
    return Device(
        name="core", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref="default",
    )


def _profile(**overrides) -> VendorProfile:
    defaults = dict(
        id="cisco_ios",
        display_name="Cisco IOS",
        netmiko_device_type="cisco_ios",
        fetch_commands=["show running-config"],
        invalid_patterns=[],
        min_length=1,
    )
    defaults.update(overrides)
    return VendorProfile(**defaults)


def test_auth_failure_raises_driver_auth_error() -> None:
    with patch(
        "tidemark.core.driver.ConnectHandler",
        side_effect=NetmikoAuthenticationException("bad creds"),
    ):
        with pytest.raises(DriverAuthError) as exc_info:
            Driver(_device(), _profile(), Credentials("u", "p")).fetch()
    assert "authentication failed" in str(exc_info.value)
    # No credentials in the message.
    assert "u" not in str(exc_info.value).replace("authentication", "")
    assert "p" not in str(exc_info.value).replace("authentication", "")


def test_timeout_raises_plain_driver_error() -> None:
    with patch(
        "tidemark.core.driver.ConnectHandler",
        side_effect=NetmikoTimeoutException("timeout"),
    ):
        with pytest.raises(DriverError) as exc_info:
            Driver(_device(), _profile(), Credentials("u", "p")).fetch()
    # Timeout is NOT an auth error.
    assert not isinstance(exc_info.value, DriverAuthError)
    assert "timeout" in str(exc_info.value)


def test_base_exception_raises_plain_driver_error() -> None:
    with patch(
        "tidemark.core.driver.ConnectHandler",
        side_effect=NetmikoBaseException("base"),
    ):
        with pytest.raises(DriverError) as exc_info:
            Driver(_device(), _profile(), Credentials("u", "p")).fetch()
    assert not isinstance(exc_info.value, DriverAuthError)


def test_driver_auth_error_is_subclass_of_driver_error() -> None:
    """Existing callers that catch DriverError still see auth failures."""
    assert issubclass(DriverAuthError, DriverError)


def test_driver_error_message_does_not_leak_credentials() -> None:
    """Neither the auth nor the timeout message interpolates a secret."""
    with patch(
        "tidemark.core.driver.ConnectHandler",
        side_effect=NetmikoAuthenticationException("bad"),
    ):
        with pytest.raises(DriverAuthError) as exc_info:
            Driver(_device(), _profile(), Credentials("alice", "s3cret")).fetch()
    msg = str(exc_info.value)
    assert "s3cret" not in msg
    assert "alice" not in msg
