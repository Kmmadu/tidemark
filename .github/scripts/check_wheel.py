"""Fail CI if the built wheel is missing the vendor profiles.

An editable install (what the test job uses) reads the source tree, so a
wheel that leaves the YAML profiles out would pass every test and still
install an app that cannot load a profile. This builds nothing itself: pass
the wheel path.

Usage: python check_wheel.py dist/tidemark-*.whl
"""

from __future__ import annotations

import sys
import zipfile

REQUIRED = ("cisco_ios", "mikrotik_routeros")


def main(path: str) -> int:
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
    yamls = [n for n in names if n.startswith("tidemark/profiles/") and n.endswith(".yaml")]
    print(f"{len(yamls)} profile YAML file(s) in {path}")
    missing = [p for p in REQUIRED if f"tidemark/profiles/{p}.yaml" not in names]
    if len(yamls) < 10 or missing:
        print(f"FAIL: profiles missing from the wheel (required: {REQUIRED}, absent: {missing})")
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
