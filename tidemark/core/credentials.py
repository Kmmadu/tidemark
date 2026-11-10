"""
tidemark.core.credentials
─────────────────────────
TEMPORARY credential source for M1 until M2's CredentialStore replaces it.

Nothing here writes credentials anywhere. Nothing here logs them.
Every caller in M1 must treat what this module returns as opaque and never
persist it.

M3.1-5b step 6:
- ``Credentials`` gains an optional ``enable_secret`` field. It is not yet
  read by any production path; M3.1-4 (credentials provider) will supply it
  from the ``CredentialStore`` and ``apply_restore`` will pass it to the
  driver only when ``profile.requires_enable`` is true.
- ``__repr__`` masks ``username``, ``password`` and (when set) ``enable_secret``.
"""

from __future__ import annotations

import getpass
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Credentials:
    """A username/password pair and optional enable secret.

    Never log or serialise this. ``__repr__`` masks all secret fields.
    """

    username: str
    password: str
    enable_secret: str | None = None

    def __repr__(self) -> str:  # pragma: no cover - defensive
        parts = ["username=<redacted>", "password=<redacted>"]
        if self.enable_secret is not None:
            parts.append("enable_secret=<redacted>")
        return f"Credentials({', '.join(parts)})"


def read_credentials(prompt_device: str | None = None) -> Credentials:
    """Return credentials from the environment, or prompt if absent.

    Args:
        prompt_device: if provided, used in the interactive prompt.
    """
    username = os.getenv("TIDEMARK_USER")
    password = os.getenv("TIDEMARK_PASS")
    if username and password:
        return Credentials(username=username, password=password)

    label = prompt_device or "device"
    if not username:
        username = input(f"Username for {label}: ")
    if not password:
        password = getpass.getpass(f"Password for {label}: ")
    if not username or not password:
        raise RuntimeError(
            "Credentials are required: set TIDEMARK_USER and TIDEMARK_PASS, "
            "or answer the prompts."
        )
    return Credentials(username=username, password=password)
