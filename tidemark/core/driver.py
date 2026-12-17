"""
tidemark.core.driver
────────────────────
The one generic driver used for every vendor.

The driver reads ``netmiko_device_type``, ``pre_commands`` and
``fetch_commands`` from a ``VendorProfile`` and does not contain any
vendor-specific logic. Adding a vendor is a YAML file, not a Python class.

The ``custom`` profile (a per-device, user-typed fetch command) is disabled
in v0.1: ``Driver`` refuses to be built for it, so no connection is ever
opened. ``device.custom_command`` is therefore never read. The column stays in
the schema (migrations are forward-only).

``fetch()`` is the backup-path fetch. ``fetch_live()`` is for the plan/apply
path where the current state on the device must be read directly. They are
identical today; step 5 (``apply_restore``) calls ``fetch_live()`` so the
distinction matters semantically.

M3.1-4 A1:
- ``DriverAuthError`` is raised for ``NetmikoAuthenticationException``,
  distinct from the base ``DriverError``. Authentication failures are not
  transient (retrying can lock TACACS/RADIUS accounts), so ``run_backup``
  does not retry them.

M3.1-4j:
- A failed ``conn.enable()`` was raised as a plain ``DriverError`` and
  retried, which is the same account-lockout risk as a failed login. Split
  by cause: ``NetmikoAuthenticationException`` and ``ValueError`` (netmiko
  raises ``ValueError("Failed to enter enable mode...")`` for a wrong
  enable secret) are auth failures and are not retried. Timeouts and other
  errors remain transient and are retried.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from netmiko import ConnectHandler
from netmiko.exceptions import (
    NetmikoAuthenticationException,
    NetmikoBaseException,
    NetmikoTimeoutException,
)

from tidemark.core.credentials import Credentials
from tidemark.core.models import Device, VendorProfile
from tidemark.core.profiles import DISABLED_PROFILE_MESSAGE, DISABLED_PROFILES

logger = logging.getLogger(__name__)


class DriverError(RuntimeError):
    """Base class for driver connection and fetch errors."""


class DriverAuthError(DriverError):
    """Raised when authentication fails.

    Distinct from the base ``DriverError`` so callers can skip retries.
    Retrying a failed password can lock the account on TACACS/RADIUS-backed
    devices.
    """


@dataclass
class FetchResult:
    """The raw text produced by ``Driver.fetch``."""

    text: str


class Driver:
    """Generic SSH driver. One class, many profiles."""

    def __init__(
        self,
        device: Device,
        profile: VendorProfile,
        credentials: Credentials,
        *,
        connect_timeout: int = 20,
    ) -> None:
        # Second guard: run_backup refuses first and returns a FAILED result,
        # so this should be unreachable. If a new caller skips run_backup it
        # still cannot open a connection with an unvalidated command.
        if profile.id in DISABLED_PROFILES:
            raise DriverError(DISABLED_PROFILE_MESSAGE)
        self._device = device
        self._profile = profile
        self._credentials = credentials
        self._connect_timeout = connect_timeout

    def _connect(self) -> ConnectHandler:
        kwargs: dict = {
            "device_type": self._profile.netmiko_device_type,
            "host": self._device.host,
            "port": self._device.port,
            "username": self._credentials.username,
            "password": self._credentials.password,
            "conn_timeout": self._connect_timeout,
        }
        if self._profile.requires_enable:
            kwargs["secret"] = (
                self._credentials.enable_secret or self._credentials.password
            )
        try:
            return ConnectHandler(**kwargs)
        except NetmikoAuthenticationException as exc:
            # Authentication failures are not transient. Raise the distinct
            # subclass so run_backup knows not to retry.
            raise DriverAuthError(
                f"authentication failed for {self._device.host}"
            ) from exc
        except NetmikoTimeoutException as exc:
            raise DriverError(
                f"timeout connecting to {self._device.host}"
            ) from exc
        except NetmikoBaseException as exc:
            raise DriverError(f"connection error: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - netmiko can raise a variety
            raise DriverError(f"unexpected connection error: {exc}") from exc

    def _fetch_commands(self) -> list[str]:
        """Return the commands to run on the device: the profile's own
        ``fetch_commands``, unchanged. Nothing on the device row can add to
        or replace them."""
        return list(self._profile.fetch_commands)

    def _fetch_with(self, conn: ConnectHandler) -> FetchResult:
        """Run the profile's fetch flow on an already-open connection."""
        if self._profile.requires_enable:
            try:
                conn.enable()
            except NetmikoAuthenticationException as exc:
                # A wrong enable secret raises the same exception class as a
                # wrong login in some netmiko versions. Treat as auth: do not
                # retry.
                raise DriverAuthError(
                    f"enable failed for {self._device.host}: {exc}"
                ) from exc
            except ValueError as exc:
                # Netmiko raises ValueError("Failed to enter enable mode...")
                # when the enable secret is refused. That is an auth failure
                # regardless of the exception class it uses. Do not retry.
                raise DriverAuthError(
                    f"enable failed for {self._device.host}: {exc}"
                ) from exc
            except Exception as exc:  # noqa: BLE001
                # Timeouts and everything else: transient, retryable.
                raise DriverError(f"enable failed: {exc}") from exc

        for cmd in self._profile.pre_commands:
            conn.send_command(cmd, read_timeout=30)

        chunks: list[str] = []
        for cmd in self._fetch_commands():
            chunks.append(conn.send_command(cmd, read_timeout=60))

        text = "\n".join(chunks)

        for pattern in self._profile.invalid_patterns:
            if re.search(pattern, text):
                raise DriverError(
                    f"output matched invalid pattern {pattern!r}"
                )

        if len(text) < self._profile.min_length:
            raise DriverError(
                f"output shorter than min_length "
                f"({len(text)} < {self._profile.min_length})"
            )

        return FetchResult(text=text)

    def fetch(self) -> FetchResult:
        """Open a connection, run the fetch flow, close, return the result."""
        conn = self._connect()
        try:
            return self._fetch_with(conn)
        finally:
            try:
                conn.disconnect()
            except Exception:  # noqa: BLE001
                pass

    def fetch_live(self) -> FetchResult:
        """Fetch the running config from the device, on a fresh connection."""
        conn = self._connect()
        try:
            return self._fetch_with(conn)
        finally:
            try:
                conn.disconnect()
            except Exception:  # noqa: BLE001
                pass
