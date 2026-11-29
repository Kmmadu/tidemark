"""resolve_credentials: explicit ref wins, no fallback, CredentialNotFound."""

from __future__ import annotations

import pytest

from tidemark.core.credentials import (
    CredentialNotFound,
    CredentialProvider,
    Credentials,
    StaticCredentialProvider,
    resolve_credentials,
)
from tidemark.core.models import Device


def _device(ref: str | None) -> Device:
    return Device(
        name="core", host="10.0.0.1", port=22,
        profile_id="cisco_ios", credential_ref=ref,
    )


class _DictProvider:
    def __init__(self, mapping: dict[str, Credentials]) -> None:
        self._mapping = mapping

    def get(self, ref: str) -> Credentials | None:
        return self._mapping.get(ref)


def test_explicit_ref_wins() -> None:
    creds_r1 = Credentials("u1", "p1")
    creds_default = Credentials("ud", "pd")
    provider = _DictProvider({"r1": creds_r1, "default": creds_default})
    assert resolve_credentials(_device("r1"), provider) is creds_r1


def test_none_ref_uses_default() -> None:
    creds_default = Credentials("ud", "pd")
    provider = _DictProvider({"default": creds_default})
    assert resolve_credentials(_device(None), provider) is creds_default


def test_default_ref_uses_default() -> None:
    creds_default = Credentials("ud", "pd")
    provider = _DictProvider({"default": creds_default})
    assert resolve_credentials(_device("default"), provider) is creds_default


def test_missing_explicit_ref_raises_not_default() -> None:
    """If a device names an explicit ref that's missing, do NOT fall back
    to the default. Wrong credentials can lock TACACS/RADIUS accounts.

    The error must NOT name the ref: a ref can be secret-shaped, and the
    message is stored in ``runs.error`` and displayed by the History page.
    """
    provider = _DictProvider({"default": Credentials("ud", "pd")})
    with pytest.raises(
        CredentialNotFound,
        match="references a credential that is not in the credential store",
    ):
        resolve_credentials(_device("r1"), provider)


def test_missing_default_ref_raises() -> None:
    provider = _DictProvider({})
    with pytest.raises(CredentialNotFound, match="no default credential"):
        resolve_credentials(_device(None), provider)


def test_missing_explicit_ref_error_does_not_name_ref() -> None:
    """The ref name is not in the message. That is the 4e-fix2 invariant."""
    provider = _DictProvider({})
    with pytest.raises(CredentialNotFound) as exc_info:
        resolve_credentials(_device("hunter2-shaped-ref"), provider)
    assert "hunter2-shaped-ref" not in str(exc_info.value)


def test_static_provider_returns_same_credentials_for_any_ref() -> None:
    creds = Credentials("u", "p")
    provider = StaticCredentialProvider(creds)
    assert provider.get("default") is creds
    assert provider.get("r1") is creds
    assert provider.get("anything") is creds


def test_credential_provider_protocol_is_satisfied_by_static() -> None:
    """A StaticCredentialProvider is structurally a CredentialProvider."""
    provider: CredentialProvider = StaticCredentialProvider(Credentials("u", "p"))
    assert provider.get("default") is not None


def test_static_provider_repr_masks_credentials() -> None:
    provider = StaticCredentialProvider(Credentials("alice", "s3cret"))
    r = repr(provider)
    assert "s3cret" not in r
    assert "alice" not in r
