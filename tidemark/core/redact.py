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
- The ``username`` rule allows ``privilege`` and ``view`` tokens between the
  name and the keyword, which Cisco IOS accepts:
  ``username admin privilege 15 secret 9 $9$...``.
- The ``snmp-server host`` rule allows the ``traps``/``informs`` and
  ``v1``/``v2c``/``v3`` and ``auth``/``noauth``/``priv`` directive tokens
  before the community value: ``snmp-server host 10.0.0.1 traps v2c
  secret123``.
"""

from __future__ import annotations

import re

# The one string every redacted value is replaced with. Do not change without
# a migration — the marker is written to disk in snapshots and audit rows.
REDACTED_MARKER = "<<TIDEMARK-REDACTED>>"

# Ordered most-specific-first. Each rule is (compiled_regex, replacement).
# The regexes use a group so the value is preserved as ``<redacted>``.
_RULES: list[tuple[re.Pattern[str], str]] = [
    # ── Cisco IOS ────────────────────────────────────────────────────────
    (re.compile(r"(?im)^(\s*(?:enable\s+(?:secret|password)\s+)(?:\d+\s+)?)(\S+)\s*$"),
     rf"\1{REDACTED_MARKER}"),
    # username NAME [privilege N] [view NAME] (secret|password) [N] VALUE
    (re.compile(
        r"(?im)^(\s*username\s+\S+(?:\s+(?:privilege|view)\s+\S+)*\s+(?:secret|password)\s+(?:\d+\s+)?)(\S+)\s*$"
    ), rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)^(\s*snmp-server\s+community\s+)(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    # snmp-server host ADDRESS [traps|informs] [v1|v2c|v3 [auth|noauth|priv]] COMMUNITY
    (re.compile(
        r"(?im)^(\s*snmp-server\s+host\s+\S+(?:\s+(?:traps|informs))?(?:\s+(?:v1|v2c|v3))?(?:\s+(?:auth|noauth|priv))?\s+)(\S+)"
    ), rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)^(\s*key-string\s+(?:\d+\s+)?)(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)^(\s*pre-shared-key\s+(?:address\s+\S+\s+key\s+(?:\d+\s+)?)?)(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)^(\s*password\s+(?:\d+\s+)?)(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)^(\s*ppp\s+chap\s+password\s+(?:\d+\s+)?)(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)^(\s*neighbor\s+\S+\s+password\s+(?:\d+\s+)?)(\S+)"),
     rf"\1{REDACTED_MARKER}"),

    # ── Additional Cisco IOS families (4g) ───────────────────────────────
    (re.compile(r"(?im)^(\s*(?:tacacs-server|radius-server)\s+key\s+(?:\d+\s+)?)(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)^(\s*ntp\s+authentication-key\s+\d+\s+md5\s+)(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)^(\s*ip\s+ospf\s+authentication-key\s+(?:\d+\s+)?)(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)^(\s*ip\s+ospf\s+message-digest-key\s+\d+\s+md5\s+(?:\d+\s+)?)(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    # snmp-server user NAME GROUP [V3 [auth (md5|sha) AUTH [priv (des|aes ...) PRIV]]]
    # Redact AUTH and PRIV hash values only, leaving the algorithm names so a
    # reviewer can see which protocol is configured. Algorithm names are not
    # secrets; the hashes they are followed by are.
    (re.compile(r"(?im)(\bsnmp-server\s+user\s+\S+\s+\S+(?:[^\n]*?\bauth\s+(?:md5|sha)\s+))(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)(\bsnmp-server\s+user\s+\S+\s+\S+(?:[^\n]*?\bpriv\s+(?:des|3des|aes(?:\s+\d+)?)\s+))(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)^(\s*crypto\s+isakmp\s+key\s+(?:\d+\s+)?)(\S+)"),
     rf"\1{REDACTED_MARKER}"),

    # ── MikroTik RouterOS ────────────────────────────────────────────────
    # Explicit forms first — the generic "password=" below covers everything,
    # but a user/ppp/secret line is common enough that a specific rule is
    # cheaper to read and easier to test.
    (re.compile(r"(?im)^(\s*/user\s+add\s+[^\n]*?\bpassword=)(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)^(\s*/ppp\s+secret\s+add\s+[^\n]*?\bpassword=)(\S+)"),
     rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?im)^(\s*/ppp\s+aaa\s+add\s+[^\n]*?\bsecret=)(\S+)"),
     rf"\1{REDACTED_MARKER}"),

    # MikroTik generic key=value forms.
    (re.compile(r"(?i)(\bpassword=)(\S+)"), rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?i)(\bsecret=)(\S+)"), rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?i)(\bkey=)(\S+)"), rf"\1{REDACTED_MARKER}"),

    # ── Generic key=value in the same line ───────────────────────────────
    (re.compile(r"(?i)\b(pass(?:word|wd|phrase)\s*=\s*)([^\s,;]+)"), rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?i)\b(token\s*=\s*)([^\s,;]+)"), rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?i)\b(psk\s*=\s*)([^\s,;]+)"), rf"\1{REDACTED_MARKER}"),
    (re.compile(r"(?i)\b(api[-_]?key\s*=\s*)([^\s,;]+)"), rf"\1{REDACTED_MARKER}"),
]


def redact(text: str | None) -> str | None:
    """Return ``text`` with any obvious secrets replaced by ``REDACTED_MARKER``.

    Returns ``None`` unchanged so callers can pass through ``None``.

    Rules run as a **pipeline**: every rule in ``_RULES`` is applied in
    order, not first-match-wins. Idempotent — ``redact(redact(x)) == redact(x)``.
    """
    if text is None:
        return None
    out = text
    for pattern, replacement in _RULES:
        out = pattern.sub(replacement, out)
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
