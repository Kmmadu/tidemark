"""
tidemark.core.redact
────────────────────
The single redaction function used by the CLI, alerts (M5), the GUI and the
SQLite ``runs.error`` column.

Applied to everything that leaves the process in a human-readable form.
Applied to a snapshot only when ``store_raw=false``; a raw snapshot
(``store_raw=true``) is a faithful copy of the device's config and must not
be altered.

Redaction replaces every secret value with ``REDACTED_MARKER``. The marker is
a single fixed string so downstream code can detect when a snapshot contains
redacted placeholders — restoring such a snapshot would set real secrets to
the placeholder text.

M3.1-4g:
- ``redact_text(text: str) -> str`` typed helper for ``redactor=`` callers.
  The base ``redact`` keeps its ``str | None -> str | None`` signature; the
  helper removes the ``None`` branch so a caller can pass
  ``Callable[[str], str]`` without ``Optional`` noise.
- Additional Cisco IOS rules: tacacs-server / radius-server key,
  ntp authentication-key, ip ospf authentication-key and
  message-digest-key, snmp-server user auth/priv, crypto isakmp key.
- Additional MikroTik rules: explicit user / ppp / ppp-secret lines.
- Redaction is a **pipeline**, not first-match-wins: every rule in ``_RULES``
  runs over the text in order. A line may match multiple rules; that is
  fine, because the value is already ``REDACTED_MARKER`` after the first
  substitution and the marker is not itself a secret. Idempotent:
  ``redact(redact(x)) == redact(x)``.

M3.1-4g-2:
- ``REDACTION_COVERED_PROFILES`` lists the profiles for which redaction is
  known to cover the vendor's secret syntax. When ``store_raw=false`` and the
  device's profile is not in this set, backups fail closed — writing raw
  would be worse than writing nothing. See ``run_backup`` for the guard.
- Every anchored rule uses ``^([ \\t]*)`` rather than ``^(\\s*)``. ``\\s``
  includes ``\\n``, which makes a rule quadratic on whitespace-only inputs;
  ``[ \\t]`` is bounded to horizontal whitespace. A 200k-blank-line input
  redacts in well under a second.
- Values may be quoted. A rule that captures a value now uses ``_VALUE``
  (``("[^"\\n]*"|\\S+)``) so ``password="a b c"`` is captured whole.
- Extra Cisco IOS rules: ``tacacs-server host H key V`` and ``radius-server
  host H ... key V``; ``vtp password V``; ``ppp pap sent-username U password
  [N] V``. ``snmp-server user`` accepts ``auth sha``, ``sha256``,
  ``sha-256``, ``sha-512``, etc.
- Block-scoped ``key`` redaction: ``redact`` runs a second pass,
  ``_redact_tacacs_radius_blocks``, that tracks ``tacacs server`` /
  ``radius server`` block boundaries and redacts any indented `` key [0-7]
  VALUE`` or `` key VALUE`` line inside a block. This replaces the earlier
  length heuristic (which only caught values ≥8 chars). The pass is
  linear; it runs once over the whole text, not once per line.
"""

from __future__ import annotations

import re

# The one string every redacted value is replaced with. Do not change without
# a migration — the marker is written to disk in snapshots and audit rows.
REDACTED_MARKER = "<<TIDEMARK-REDACTED>>"

# Profiles for which redaction is known to cover the vendor's secret syntax.
# When ``store_raw=false`` and the device's profile is not in this set,
# backups fail closed. This is a safety measure, not a quality judgement:
# a profile not in the list may have perfectly good rules that were simply
# not audited, and a raw snapshot of an unaudited profile is better than a
# redacted one with a missing rule. The list expands as 4g-3 and later
# patches add vendor coverage.
REDACTION_COVERED_PROFILES: frozenset[str] = frozenset({
    "cisco_ios",
    "mikrotik_routeros",
})

# Value pattern: a quoted string (no newline inside) or a non-whitespace
# token. Used as the second capture group in every rule that redacts a
# value. The quotes, when present, are captured and replaced along with the
# value so a stored snapshot cannot carry a partial `password="abc`.
_VALUE = r'("[^"\n]*"|\S+)'

# Ordered most-specific-first. Each rule is (compiled_regex, replacement).
# The regexes use a group so the value is preserved as ``<redacted>``.
# All anchors use ``[ \t]*`` rather than ``\s*`` for ReDoS safety.
#
# NOTE: block-form `` key`` lines are handled by
# ``_redact_tacacs_radius_blocks`` below, not by a rule in this list. A
# single-pass rule cannot see the surrounding ``tacacs server`` / ``radius
# server`` block without a length heuristic, and a length heuristic is not a
# rule.
_RULES: list[tuple[re.Pattern[str], str]] = [
    # ── Cisco IOS ────────────────────────────────────────────────────────
    (re.compile(
        rf"(?im)^([ \t]*(?:enable\s+(?:secret|password)\s+)(?:\d+\s+)?)({_VALUE})\s*$"
    ), rf"\1{REDACTED_MARKER}"),
    (re.compile(
        rf"(?im)^([ \t]*username\s+\S+(?:\s+(?:privilege|view)\s+\S+)*\s+(?:secret|password)\s+(?:\d+\s+)?)({_VALUE})\s*$"
    ), rf"\1{REDACTED_MARKER}"),
    (re.compile(rf"(?im)^([ \t]*snmp-server\s+community\s+)({_VALUE})"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(
        rf"(?im)^([ \t]*snmp-server\s+host\s+\S+(?:\s+(?:traps|informs))?(?:\s+(?:v1|v2c|v3))?(?:\s+(?:auth|noauth|priv))?\s+)({_VALUE})"
    ), rf"\1{REDACTED_MARKER}"),
    (re.compile(rf"(?im)^([ \t]*key-string\s+(?:\d+\s+)?)({_VALUE})"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(
        rf"(?im)^([ \t]*pre-shared-key\s+(?:address\s+\S+\s+key\s+(?:\d+\s+)?)?)({_VALUE})"
    ), rf"\1{REDACTED_MARKER}"),
    (re.compile(rf"(?im)^([ \t]*password\s+(?:\d+\s+)?)({_VALUE})"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(rf"(?im)^([ \t]*ppp\s+chap\s+password\s+(?:\d+\s+)?)({_VALUE})"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(rf"(?im)^([ \t]*neighbor\s+\S+\s+password\s+(?:\d+\s+)?)({_VALUE})"),
     rf"\1{REDACTED_MARKER}"),

    # ── Additional Cisco IOS families (4g) ───────────────────────────────
    (re.compile(
        rf"(?im)^([ \t]*(?:tacacs-server|radius-server)\s+key\s+(?:\d+\s+)?)({_VALUE})"
    ), rf"\1{REDACTED_MARKER}"),
    (re.compile(
        rf"(?im)^([ \t]*ntp\s+authentication-key\s+\d+\s+md5\s+)({_VALUE})"
    ), rf"\1{REDACTED_MARKER}"),
    (re.compile(
        rf"(?im)^([ \t]*ip\s+ospf\s+authentication-key\s+(?:\d+\s+)?)({_VALUE})"
    ), rf"\1{REDACTED_MARKER}"),
    (re.compile(
        rf"(?im)^([ \t]*ip\s+ospf\s+message-digest-key\s+\d+\s+md5\s+(?:\d+\s+)?)({_VALUE})"
    ), rf"\1{REDACTED_MARKER}"),
    (re.compile(
        rf"(?im)(\bsnmp-server\s+user\s+\S+\s+\S+(?:[^\n]*?\bauth\s+(?:md5|sha(?:[-_]?\d+)?)\s+))({_VALUE})"
    ), rf"\1{REDACTED_MARKER}"),
    (re.compile(
        rf"(?im)(\bsnmp-server\s+user\s+\S+\s+\S+(?:[^\n]*?\bpriv\s+(?:des|3des|aes(?:\s+\d+)?)\s+))({_VALUE})"
    ), rf"\1{REDACTED_MARKER}"),
    (re.compile(
        rf"(?im)^([ \t]*crypto\s+isakmp\s+key\s+(?:\d+\s+)?)({_VALUE})"
    ), rf"\1{REDACTED_MARKER}"),

    # ── Additional Cisco IOS forms (4g-2) ────────────────────────────────
    # Flat form with host: tacacs-server host H key V, radius-server host H
    # [auth-port N acct-port M] key V.
    (re.compile(
        rf"(?im)^([ \t]*(?:tacacs-server|radius-server)\s+host\s+\S+(?:[^\n]*?\bkey\s+(?:[0-7]\s+)?))({_VALUE})\s*$"
    ), rf"\1{REDACTED_MARKER}"),
    # vtp password V
    (re.compile(
        rf"(?im)^([ \t]*vtp\s+password\s+)({_VALUE})"
    ), rf"\1{REDACTED_MARKER}"),
    # ppp pap sent-username U password [N] V
    (re.compile(
        rf"(?im)^([ \t]*ppp\s+pap\s+sent-username\s+\S+\s+password\s+(?:\d+\s+)?)({_VALUE})"
    ), rf"\1{REDACTED_MARKER}"),

    # ── MikroTik RouterOS ────────────────────────────────────────────────
    (re.compile(rf"(?im)^([ \t]*/user\s+add\s+[^\n]*?\bpassword=)({_VALUE})"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(rf"(?im)^([ \t]*/ppp\s+secret\s+add\s+[^\n]*?\bpassword=)({_VALUE})"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(rf"(?im)^([ \t]*/ppp\s+aaa\s+add\s+[^\n]*?\bsecret=)({_VALUE})"),
     rf"\1{REDACTED_MARKER}"),

    # MikroTik generic key=value forms (unquoted or quoted).
    (re.compile(rf"(?i)(\bpassword=)({_VALUE})"), rf"\1{REDACTED_MARKER}"),
    (re.compile(rf"(?i)(\bsecret=)({_VALUE})"), rf"\1{REDACTED_MARKER}"),
    (re.compile(rf"(?i)(\bkey=)({_VALUE})"), rf"\1{REDACTED_MARKER}"),

    # ── Generic key=value in the same line ───────────────────────────────
    (re.compile(rf"(?i)\b(pass(?:word|wd|phrase)\s*=\s*)({_VALUE})"), rf"\1{REDACTED_MARKER}"),
    (re.compile(rf"(?i)\b(token\s*=\s*)({_VALUE})"), rf"\1{REDACTED_MARKER}"),
    (re.compile(rf"(?i)\b(psk\s*=\s*)({_VALUE})"), rf"\1{REDACTED_MARKER}"),
    (re.compile(rf"(?i)\b(api[-_]?key\s*=\s*)({_VALUE})"), rf"\1{REDACTED_MARKER}"),
]


# ── Block-scoped tacacs/radius key redaction ──────────────────────────────
#
# A Cisco IOS config has either a flat form::
#
#     tacacs-server key 7 abc123
#
# or a block form::
#
#     tacacs server TAC1
#      key 7 abc123
#
# The flat form is caught by a rule in ``_RULES`` above. The block form
# cannot be caught by a single-line rule without a length heuristic, and a
# length heuristic is not a rule. This pass tracks block boundaries and
# redacts the value of any indented ``key`` line inside a block, with no
# length test.

_BLOCK_HEADER_RE = re.compile(
    r"^[ \t]*(?:tacacs|radius)\s+server\s+\S+", re.IGNORECASE,
)
_INDENTED_KEY_RE = re.compile(r"^([ \t]+key\s+(?:[0-7]\s+)?)(\S.*)$")
_NON_INDENTED_RE = re.compile(r"^[^ \t]")


def _redact_tacacs_radius_blocks(text: str) -> str:
    """Second pass: redact indented `` key`` lines inside tacacs/radius blocks.

    Linear in the number of lines. Runs once over the whole text, not once
    per line. ``in_block`` is reset by any line that starts at column 0 (a
    new stanza or separator), which is how Cisco IOS delimits blocks.
    """
    if "server" not in text:
        # Fast path: no possible header. Saves the split for configs that
        # have no tacacs/radius block at all (the common case for non-Cisco
        # profiles that reach this function).
        return text
    lines = text.split("\n")
    out: list[str] = []
    in_block = False
    for line in lines:
        if _BLOCK_HEADER_RE.match(line):
            in_block = True
            out.append(line)
            continue
        if in_block and line and _NON_INDENTED_RE.match(line):
            in_block = False
        if in_block:
            m = _INDENTED_KEY_RE.match(line)
            if m:
                out.append(f"{m.group(1)}{REDACTED_MARKER}")
                continue
        out.append(line)
    return "\n".join(out)


def redact(text: str | None) -> str | None:
    """Return ``text`` with any obvious secrets replaced by ``REDACTED_MARKER``.

    Returns ``None`` unchanged so callers can pass through ``None``.

    Rules in ``_RULES`` run as a pipeline: every rule is applied in order,
    not first-match-wins. Idempotent — ``redact(redact(x)) == redact(x)``.
    A second pass (``_redact_tacacs_radius_blocks``) handles block-form
    `` key`` lines that need surrounding context to recognise.
    """
    if text is None:
        return None
    out = text
    for pattern, replacement in _RULES:
        out = pattern.sub(replacement, out)
    out = _redact_tacacs_radius_blocks(out)
    return out


def redact_text(text: str) -> str:
    """Typed helper for callers that need ``Callable[[str], str]``.

    ``run_backup(..., redactor=redact_text)`` is the intended use. The base
    :func:`redact` keeps its ``str | None -> str | None`` signature; this
    wrapper removes the ``Optional`` so the parameter can be typed strictly
    without loosening it.
    """
    out = redact(text)
    return out if out is not None else ""


def redact_lines(lines: list[str]) -> list[str]:
    """Apply :func:`redact` line by line, preserving line count."""
    return [redact(line) or "" for line in lines]


def contains_redaction_marker(text: str | None) -> bool:
    """Return True if ``text`` contains the redaction marker."""
    return text is not None and REDACTED_MARKER in text
