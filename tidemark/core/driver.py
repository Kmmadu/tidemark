"""
tidemark.core.driver
────────────────────
The one generic driver used for every vendor.

The driver reads ``netmiko_device_type``, ``pre_commands`` and
``fetch_commands`` from a ``VendorProfile`` and does not contain any
vendor-specific logic. Adding a vendor is a YAML file, not a Python class.

For the ``custom`` profile, ``device.custom_command`` (when set) overrides
``profile.fetch_commands``. This is the universal-vendor escape hatch: the
user types the fetch command themselves in ``device add --custom-command``.
No other profile accepts a per-device override — a vendor profile's fetch
command is part of its contract with ``invalid_patterns``/``min_length``.

M3.1-5b step 3 introduces ``fetch_live()``, which step 4 uses when a live
read against the running config is required (plan/apply current-state
checks). Today ``fetch()`` and ``fetch_live()`` produce identical results.
They will diverge in step 4: ``fetch()`` will be for the backup path, and
``fetch_live()`` will always re-read the device.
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

logger = logging.getLogger(__name__)


class DriverError(RuntimeError):
    """Raised for connection and fetch errors that callers should catch."""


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
            kwargs["secret"] = self._credentials.password
        try:
            return ConnectHandler(**kwargs)
        except NetmikoAuthenticationException as exc:
            raise DriverError(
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
        """Return the commands to run on the device.

        For the ``custom`` profile with a per-device override, that override
        wins. Otherwise the profile's ``fetch_commands`` are used unchanged.
        """
        if (
            self._profile.id == "custom"
            and self._device.custom_command
        ):
            return [self._device.custom_command]
        return list(self._profile.fetch_commands)

    def _fetch_with(self, conn: ConnectHandler) -> FetchResult:
        """Run the profile's fetch flow on an already-open connection.

        Shared by ``fetch()`` and ``fetch_live()``. Does not open or close
        the connection — the caller owns its lifecycle.
        """
        if self._profile.requires_enable:
            try:
                conn.enable()
            except Exception as exc:  # noqa: BLE001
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
        """Open a connection, run the fetch flow, close, return the result.

        This is the backup-path fetch. It will be replaced in step 4 with a
        call that only runs when the backup job needs a fresh read; the
        ``apply_restore`` verification path will use ``fetch_live()``.
        """
        conn = self._connect()
        try:
            return self._fetch_with(conn)
        finally:
            try:
                conn.disconnect()
            except Exception:  # noqa: BLE001
                pass

    def fetch_live(self) -> FetchResult:
        """Fetch the running config from the device, on a fresh connection.

        Identical to ``fetch()`` today. Step 4 makes the distinction
        meaningful: ``plan_restore`` and ``apply_restore`` will call
        ``fetch_live()`` when the current state on the device must be read
        directly, not the committed backup.
        """
        conn = self._connect()
        try:
            return self._fetch_with(conn)
        finally:
            try:
                conn.disconnect()
            except Exception:  # noqa: BLE001
                pass
