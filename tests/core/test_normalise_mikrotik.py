"""RouterOS 7 exports start with a timestamp line; it must not count as a change.

Found on a real CHR (RouterOS 7.21.5): without this, every backup differed.
"""

from __future__ import annotations

from tidemark.core.normalise import normalise
from tidemark.core.profiles import ProfileRegistry

BODY = """\
# system id = AxjdXAqsviP
#
/interface ethernet set [ find default-name=ether1 ] disable-running-check=no
/system identity set name=Router1
"""


def _patterns() -> list[str]:
    return ProfileRegistry().get("mikrotik_routeros").volatile_patterns


def test_header_timestamp_does_not_change_the_hash() -> None:
    first = "# 2026-12-19 09:55:29 by RouterOS 7.21.5\n" + BODY
    later = "# 2026-12-19 10:14:02 by RouterOS 7.21.5\n" + BODY
    a, b = normalise(first, _patterns()), normalise(later, _patterns())
    assert a.sha256 == b.sha256
    assert "by RouterOS" not in a.text


def test_a_real_config_change_still_changes_the_hash() -> None:
    header = "# 2026-12-19 09:55:29 by RouterOS 7.21.5\n"
    before = normalise(header + BODY, _patterns())
    after = normalise(
        header + BODY + "/ip firewall address-list add address=192.0.2.1 list=t\n",
        _patterns(),
    )
    assert before.sha256 != after.sha256


def test_stable_lines_are_kept() -> None:
    text = normalise("# 2026-12-19 09:55:29 by RouterOS 7.21.5\n" + BODY, _patterns()).text
    assert "system identity set name=Router1" in text
    assert "# system id = AxjdXAqsviP" in text
