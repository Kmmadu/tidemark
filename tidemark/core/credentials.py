"""
tidemark.core.credentials
─────────────────────────
Credential data types, the CredentialProvider Protocol, the credential
error classes, and the resolution rules that map a ``Device.credential_ref``
to a ``Credentials`` object.

The error classes live here (not in store) so both core and store can raise
and catch them without a dependency loop. ``tidemark.store.credentials``
re-exports them.

``CredentialProvider`` is a minimal Protocol — ``get(ref) -> Credentials | None``.
The store's ``CredentialStore`` does NOT satisfy it structurally (its ``get``
returns a tuple); wrap a store in
``tidemark.store.credentials.StoreCredentialProvider`` before passing it as a
provider. ``StaticCredentialProvider`` is a trivial fixed-credentials
provider for ``--use-env-credentials`` and tests.

TEMPORARY: ``read_credentials()`` reads ``TIDEMARK_USER`` / ``TIDEMARK_PASS``
from the environment or prompts via getpass. It is only used by the CLI's
``--use-env-credentials`` path and by tests. Production paths use the store.

M3.1-4 A1:
- ``CredentialNotFound`` moves here from store.
- ``CredentialProvider`` Protocol + ``StaticCredentialProvider`` added.
- ``resolve_credentials(device, provider)`` added with no fallback when the
  device names an explicit ref that is missing.

M3.1-4h:
- ``CredentialError`` is the common base for every credential-related
  exception in core and store. Callers that want to catch "any credential
  failure" catch ``CredentialError``. Callers that want a narrower behaviour
  catch the specific subclass.
- ``CredentialStoreLocked`` moves here from store so ``core.engine`` can
  raise it from ``run_many`` without importing store (the frozen rule is
  that core never imports store). ``tidemark.store.credentials`` re-exports
  it. ``CredentialStoreError`` in store also inherits ``CredentialError``,
  so a single ``except CredentialError`` in the GUI catches every
  credential-side failure with one message.
"""

from __future__ import annotations

import getpass
import os
from dataclasses import dataclass
from typing import Protocol

from tidemark.core.models import Device

# ── Exceptions ──────────────────────────────────────────────────────────────

class CredentialError(RuntimeError):
    """Common base for every credential-related error in core and store.

    Catching ``CredentialError`` catches ``CredentialNotFound``,
    ``CredentialStoreLocked`` and every ``CredentialStoreError`` from the
    store layer. Callers that want to handle them differently catch the
    specific subclass instead.
    """


class CredentialNotFound(CredentialError):
    """Raised when a credential ref is not present in the provider.

    For explicit per-device refs, this is never softened to a fallback: the
    wrong credentials against a TACACS/RADIUS-backed device can lock the
    account.
    """


class CredentialStoreLocked(CredentialError):
    """Raised when a locked store is read from a context that cannot prompt.

    Lives in core so ``core.engine`` can propagate it without importing
    store. Re-exported from ``tidemark.store.credentials`` for compatibility
    with existing call sites.

    A locked store in a worker thread (where ``getpass`` would block) must
    surface this so the GUI can prompt the user on the main thread.
    """


# ── Data ───────────────────────────────────────────────────────────────────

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


# ── Provider Protocol ──────────────────────────────────────────────────────

class CredentialProvider(Protocol):
    """Minimal interface for credential lookup by ref name.

    Returns ``None`` when the ref is absent — callers convert that to
    ``CredentialNotFound`` via :func:`resolve_credentials`. A store must be
    wrapped in ``StoreCredentialProvider`` to satisfy this Protocol.
    """

    def get(self, ref: str) -> Credentials | None: ...


class StaticCredentialProvider:
    """A provider that returns one fixed ``Credentials`` for any ref.

    Used by ``--use-env-credentials`` (wrapping ``read_credentials()``) and
    by tests that pass a fixed ``Credentials`` where a provider is now
    required.
    """

    def __init__(self, credentials: Credentials) -> None:
        self._credentials = credentials

    def get(self, ref: str) -> Credentials | None:  # noqa: ARG002 - any ref
        return self._credentials

    def __repr__(self) -> str:  # pragma: no cover - defensive
        return "StaticCredentialProvider(<redacted>)"


# ── Resolution ─────────────────────────────────────────────────────────────

DEFAULT_REF = "default"


def resolve_credentials(device: Device, provider: CredentialProvider) -> Credentials:
    """Return the credentials for ``device``, or raise ``CredentialNotFound``.

    Rules:

    * If ``device.credential_ref`` is ``None`` or ``"default"``, look up
      ``"default"``. If it's missing → ``CredentialNotFound``.
    * Otherwise, look up ``device.credential_ref``. If it's missing →
      ``CredentialNotFound``. **No fallback to the default ref** — wrong
      credentials can lock accounts on TACACS/RADIUS.
    """
    ref = device.credential_ref or DEFAULT_REF
    if ref == DEFAULT_REF:
        found = provider.get(DEFAULT_REF)
        if found is None:
            raise CredentialNotFound(
                f"no default credential configured; "
                f"run `tidemark credentials set {DEFAULT_REF}` "
                f"or use --use-env-credentials"
            )
        return found

    found = provider.get(ref)
    if found is None:
        # The ref name is NOT included: a ref can be secret-shaped, and
        # this message is stored in ``runs.error`` and displayed by the
        # History page. The device name (hostname) is not a secret and is
        # included for context. The operator knows which ref the device
        # uses; the ref name does not need to be repeated in the error.
        raise CredentialNotFound(
            f"device {device.name!r} references a credential that is not "
            f"in the credential store; set it with "
            f"`tidemark credentials set <ref>`"
        )
    return found


# ── Temporary env/getpass source (CLI --use-env-credentials only) ─────────

def read_credentials(prompt_device: str | None = None) -> Credentials:
    """Return credentials from the environment, or prompt if absent.

    Only used by the CLI's ``--use-env-credentials`` and by tests.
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
