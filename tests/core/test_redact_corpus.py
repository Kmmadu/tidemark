"""Corpus of per-vendor redaction cases.

Pure string fixtures, no live CHR, no network. Each case asserts two things
about ``redact(line)``: the forbidden substring is gone, and the marker is
present. Non-secret lines are asserted unchanged in a separate table so an
over-broad rule (one that eats benign text) is caught.

Any vendor not in this table has **no redaction coverage**. That is the
state of fortinet, juniper_junos, huawei, arista_eos, cisco_asa,
cisco_nxos and ubiquiti_edgeswitch at the time of writing; see the 4g-3
follow-up patch.

Invariant test ``test_covered_profiles_have_corpus`` asserts that every
profile ID in ``REDACTION_COVERED_PROFILES`` has at least one secret case
in this file. Adding a profile to the covered set without adding a corpus
case will fail that test. That is the point.
"""

from __future__ import annotations

import pytest

from tidemark.core.redact import (
    REDACTED_MARKER,
    REDACTION_COVERED_PROFILES,
    redact,
)

SECRET_CASES = [
    # ── Cisco IOS ────────────────────────────────────────────────────────
    ("cisco_ios", "enable secret 5 abc123def456\n", "abc123def456"),
    ("cisco_ios", "enable password 7 0822455D0A16\n", "0822455D0A16"),
    ("cisco_ios", "enable secret 9 $9$abcDEFghi\n", "$9$abcDEFghi"),
    ("cisco_ios", "username admin secret 5 abcdef1234\n", "abcdef1234"),
    ("cisco_ios", "username admin password 7 0822455D0A16\n", "0822455D0A16"),
    ("cisco_ios", "username admin privilege 15 secret 9 $9$abcdefgh\n", "$9$abcdefgh"),
    ("cisco_ios", "username admin privilege 15 password 7 abc1234\n", "abc1234"),
    ("cisco_ios", "snmp-server community publicstring RO\n", "publicstring"),
    ("cisco_ios", "snmp-server host 10.0.0.1 traps v2c secret123\n", "secret123"),
    ("cisco_ios", " key-string SECRETKEY\n", "SECRETKEY"),
    ("cisco_ios", "pre-shared-key address 10.0.0.1 key psk12345\n", "psk12345"),
    ("cisco_ios", " password 7 0822455D0A16\n", "0822455D0A16"),
    ("cisco_ios", "ppp chap password 7 abcdef\n", "abcdef"),
    ("cisco_ios", "neighbor 10.0.0.1 password 7 abcdef\n", "abcdef"),
    ("cisco_ios", "tacacs-server key 7 abcdef1234\n", "abcdef1234"),
    ("cisco_ios", "radius-server key 7 abcdef1234\n", "abcdef1234"),
    ("cisco_ios", "ntp authentication-key 1 md5 abcdef1234\n", "abcdef1234"),
    ("cisco_ios", "ip ospf authentication-key 7 abcdef\n", "abcdef"),
    ("cisco_ios", "ip ospf message-digest-key 1 md5 7 abcdef\n", "abcdef"),
    ("cisco_ios", "crypto isakmp key abcdef address 10.0.0.1\n", "abcdef"),

    ("cisco_ios",
     "snmp-server user monitor GROUP v3 auth sha myauthsecret priv aes 128 myprivsecret\n",
     "myauthsecret"),
    ("cisco_ios",
     "snmp-server user monitor GROUP v3 auth sha myauthsecret priv aes 128 myprivsecret\n",
     "myprivsecret"),
    ("cisco_ios",
     "snmp-server user monitor GROUP v3 auth sha256 myauthsecret\n",
     "myauthsecret"),
    ("cisco_ios",
     "snmp-server user monitor GROUP v3 auth sha-256 myauthsecret\n",
     "myauthsecret"),

    ("cisco_ios", "tacacs server TAC1\n key 7 abcdef1234\n", "abcdef1234"),
    ("cisco_ios", "radius server RAD1\n key abcdef1234\n", "abcdef1234"),

    ("cisco_ios", "tacacs-server host 10.0.0.1 key 7 abcdef1234\n", "abcdef1234"),
    ("cisco_ios", "radius-server host 10.0.0.1 auth-port 1812 key abcdef1234\n", "abcdef1234"),

    ("cisco_ios", "vtp password vtpsecret\n", "vtpsecret"),

    ("cisco_ios", "ppp pap sent-username alice password 7 abcdef\n", "abcdef"),
    ("cisco_ios", "ppp pap sent-username alice password mypapsecret\n", "mypapsecret"),

    ("cisco_ios", 'username admin secret 5 "a b c"\n', "a b c"),

    # ── MikroTik RouterOS ────────────────────────────────────────────────
    ("mikrotik_routeros", "/user add name=admin password=hunter2\n", "hunter2"),
    ("mikrotik_routeros",
     "/ppp secret add name=user1 password=pppppp\n", "pppppp"),
    ("mikrotik_routeros",
     "/ppp aaa add service=ppp secret=s3cret\n", "s3cret"),
    ("mikrotik_routeros",
     "/interface wireless security-profiles add name=sec wpa2-pre-shared-key=12345678\n",
     "12345678"),
    ("mikrotik_routeros",
     '/user add name=admin password="a b c"\n', "a b c"),
    ("mikrotik_routeros",
     '/interface wireless security-profiles add name=sec wpa2-pre-shared-key="a b c"\n',
     "a b c"),
]


@pytest.mark.parametrize("vendor,line,forbidden", SECRET_CASES)
def test_secret_is_redacted(vendor: str, line: str, forbidden: str) -> None:
    out = redact(line)
    assert out is not None
    assert REDACTED_MARKER in out, (vendor, line)
    assert forbidden not in out, (vendor, line)


NON_SECRET_CASES = [
    ("cisco_ios", "hostname r1\n"),
    ("cisco_ios", "interface GigabitEthernet0/1\n"),
    ("cisco_ios", " ip address 10.0.0.1 255.255.255.0\n"),
    ("cisco_ios", " no shutdown\n"),
    ("cisco_ios", "line con 0\n"),
    ("cisco_ios", "!\n"),
    ("cisco_ios", "version 15.2\n"),
    ("cisco_ios", "description Uplink to core\n"),
    ("cisco_ios", "key chain KC\n"),
    ("cisco_ios", " key 1\n"),
    ("cisco_ios", "tacacs server TAC1\n"),
    ("cisco_ios", "radius server RAD1\n"),
    ("mikrotik_routeros", "/ip address print\n"),
    ("mikrotik_routeros", "/system identity print\n"),
    ("mikrotik_routeros", "# jan/01/2024 00:00:00 by RouterOS\n"),
]


@pytest.mark.parametrize("vendor,line", NON_SECRET_CASES)
def test_non_secret_untouched(vendor: str, line: str) -> None:
    assert redact(line) == line, vendor


def test_covered_profiles_have_corpus() -> None:
    """Every profile in ``REDACTION_COVERED_PROFILES`` must have at least one
    secret case in this file.

    Adding a profile to the covered set without adding a corpus case would
    be a silent expansion of what "redacted" means. This test catches that.
    """
    covered_vendors = {vendor for vendor, _line, _forbidden in SECRET_CASES}
    missing = REDACTION_COVERED_PROFILES - covered_vendors
    assert not missing, (
        f"REDACTION_COVERED_PROFILES lists {sorted(missing)} but the corpus "
        f"has no secret cases for them. Add cases or remove the profile."
    )
