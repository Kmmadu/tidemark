"""Redaction timing guards.

Three tests, each with a distinct purpose:

1. ``test_redact_1mb_under_5_seconds`` — volume test. A 1 MB config goes
   through ``redact`` in under 5 seconds. The bound is generous; it exists
   to catch a rule that has become catastrophically slower, not to prove
   speed. On a dev machine this is well under 1 second; on a slow CI runner
   it can be 1-2 seconds. 5.0 s leaves room for a slow runner without
   hiding a regression that would push it to tens of seconds.

2. ``test_redact_linearity_ratio`` — the real guard. Time at 1 MB divided
   by time at 256 KB. Linear behaviour gives a ratio near 4 (4x the input,
   4x the time). Quadratic behaviour gives a ratio near 16 (4x the input,
   16x the time). The assertion is ``ratio < 8.0``, which fails a quadratic
   rule and passes a linear one. Uses best-of-3 at each size to reduce noise
   from other processes on the CI runner. Ratio, not wall clock, is the
   real guard.

3. ``test_redact_200k_blank_lines_under_5_seconds`` — ReDoS guard. Rules
   anchored with ``^(\\s*)`` are quadratic on whitespace because ``\\s``
   includes ``\\n``; the 4g-2 change to ``^([ \\t]*)`` makes them linear.
   If this ever regresses to ``\\s``, this input blows past the bound.
"""

from __future__ import annotations

import time

from tidemark.core.redact import redact


def _synthetic_config(size_bytes: int) -> str:
    base = (
        "interface GigabitEthernet0/1\n"
        " description some text for length\n"
        " no shutdown\n"
        "!\n"
    )
    repeats = max(1, size_bytes // len(base))
    return base * repeats


def _best_of(n: int, fn) -> float:  # noqa: ANN001
    best = float("inf")
    for _ in range(n):
        start = time.monotonic()
        fn()
        elapsed = time.monotonic() - start
        if elapsed < best:
            best = elapsed
    return best


def test_redact_1mb_under_5_seconds() -> None:
    text = _synthetic_config(1024 * 1024)
    assert len(text.encode("utf-8")) >= 1024 * 1024 - 1024

    start = time.monotonic()
    out = redact(text)
    elapsed = time.monotonic() - start

    assert out is not None
    assert elapsed < 5.0, f"redact took {elapsed:.2f}s on 1 MB"


def test_redact_linearity_ratio() -> None:
    """Time ratio 1 MB / 256 KB must be under 8.0.

    Linear behaviour: 4x input, ~4x time. Quadratic behaviour: 4x input,
    ~16x time. The 8.0 threshold is midway; a linear rule with typical
    noise stays well below 8, a quadratic rule lands near 16.

    Best-of-3 at each size reduces noise. Both measurements use the same
    synthetic shape, so the only difference is length.
    """
    small_text = _synthetic_config(256 * 1024)
    large_text = _synthetic_config(1024 * 1024)

    t_small = _best_of(3, lambda: redact(small_text))
    t_large = _best_of(3, lambda: redact(large_text))

    # Guard against a 0-timer: if small is faster than the resolution of
    # the clock, the ratio is meaningless. On any modern machine 256 KB
    # through 24 rules takes tens of milliseconds, well above resolution.
    assert t_small > 0.001, f"t_small={t_small:.4f}s is too small to measure a ratio"

    ratio = t_large / t_small
    assert ratio < 8.0, (
        f"redact is not linear: 1 MB took {t_large:.3f}s vs 256 KB "
        f"{t_small:.3f}s (ratio {ratio:.2f}; linear ~4, quadratic ~16)"
    )


def test_redact_200k_blank_lines_under_5_seconds() -> None:
    """ReDoS guard: 200k whitespace-only lines must not blow up."""
    text = " \n" * 200_000
    start = time.monotonic()
    out = redact(text)
    elapsed = time.monotonic() - start

    assert out is not None
    assert elapsed < 5.0, f"redact took {elapsed:.2f}s on 200k blank lines"
