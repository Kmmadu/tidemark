"""The redaction marker is a single stable string and detectable."""

from __future__ import annotations

from tidemark.core.redact import (
    REDACTED_MARKER,
    contains_redaction_marker,
    redact,
    redact_text,
)


def test_marker_is_stable() -> None:
    assert REDACTED_MARKER == "<<TIDEMARK-REDACTED>>"


def test_redact_emits_marker_cisco() -> None:
    out = redact("username admin secret 5 abcdef\n")
    assert out is not None and REDACTED_MARKER in out
    assert "abcdef" not in out


def test_redact_emits_marker_mikrotik() -> None:
    out = redact("/user add name=admin password=hunter2\n")
    assert out is not None and REDACTED_MARKER in out
    assert "hunter2" not in out


def test_contains_marker() -> None:
    assert contains_redaction_marker(f"x {REDACTED_MARKER} y") is True
    assert contains_redaction_marker("no secrets here") is False
    assert contains_redaction_marker(None) is False


def test_redact_is_idempotent() -> None:
    """Applying redact twice gives the same result as once.

    The rules run as a pipeline, not first-match-wins. A second pass over
    the already-redacted text must not corrupt the marker or leave a
    secret behind.
    """
    sample = (
        "username admin secret 5 abcdef\n"
        "enable secret 9 $9$xyz\n"
        "snmp-server community publicstring RO\n"
        "/user add name=admin password=hunter2\n"
        "/ip address print\n"
    )
    once = redact(sample)
    assert once is not None
    twice = redact(once)
    assert twice == once


def test_redact_text_is_str() -> None:
    """redact_text returns str, never None, so it satisfies Callable[[str], str]."""
    assert isinstance(redact_text("plain text"), str)
    assert isinstance(redact_text(""), str)
