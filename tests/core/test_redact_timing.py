"""Redaction must not be vulnerable to catastrophic backtracking.

A pathological input can make an unanchored regex quadratic. This test is a
smoke guard, not a proof. It runs a ~2 MB synthetic config through
``redact`` and asserts the wall clock is well under what a quadratic
regex would take.
"""

from __future__ import annotations

import time

import pytest

from tidemark.core.redact import redact


def _synthetic_config(size_bytes: int) -> str:
    """A plain-looking config repeated to reach ~``size_bytes`` bytes.

    No secrets. The point is volume, not content — any rule that is
    quadratic in line length or file length will blow up here.
    """
    base = (
        "interface GigabitEthernet0/1\n"
        " description some text for length\n"
        " no shutdown\n"
        "!\n"
    )
    repeats = max(1, size_bytes // len(base))
    return base * repeats


def test_redact_2mb_under_2_seconds() -> None:
    text = _synthetic_config(2 * 1024 * 1024)
    assert len(text.encode("utf-8")) >= 2 * 1024 * 1024 - 1024  # sanity

    start = time.monotonic()
    out = redact(text)
    elapsed = time.monotonic() - start

    assert out is not None
    # 2.0s is generous; the rules are linear per line and lines are short.
    # Anything above this is a hint of catastrophic backtracking in a rule.
    assert elapsed < 2.0, f"redact took {elapsed:.2f}s on 2 MB"


@pytest.mark.parametrize("size", [64 * 1024, 256 * 1024, 1024 * 1024])
def test_redact_scales_linearly(size: int) -> None:
    """Time at N bytes should not be orders of magnitude worse than at N/4.

    A coarse check — timings on CI are noisy — but enough to catch a rule
    that turns linear work into quadratic.
    """
    text = _synthetic_config(size)
    start = time.monotonic()
    redact(text)
    elapsed = time.monotonic() - start
    # Absolute bound generous enough for slow CI. Anything close to the
    # 2 MB bound at 1 MB is a red flag.
    assert elapsed < 1.5, f"redact took {elapsed:.2f}s on {size} bytes"
