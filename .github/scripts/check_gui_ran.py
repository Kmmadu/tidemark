"""Fail CI if the GUI tests did not really run.

PySide6 missing, or an import error in a GUI conftest, makes every GUI test
skip through ``pytest.importorskip``. The suite stays green and nothing in
the GUI is protected. ``--collect-only`` cannot see that, because skipped
tests are still collected. This reads the JUnit report from the real run and
requires at least ``MIN_TESTS`` GUI tests, none skipped, none failed.

Usage: python check_gui_ran.py junit.xml
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET

MIN_TESTS = 10  # the GUI suite is far larger; this only has to catch "none ran"


def main(path: str) -> int:
    root = ET.parse(path).getroot()
    total = skipped = failed = 0
    for case in root.iter("testcase"):
        if not case.get("classname", "").startswith("tests.gui"):
            continue
        total += 1
        if case.find("skipped") is not None:
            skipped += 1
        if case.find("failure") is not None or case.find("error") is not None:
            failed += 1
    print(f"GUI tests: {total} total, {skipped} skipped, {failed} failed")
    if total < MIN_TESTS:
        print(f"FAIL: expected at least {MIN_TESTS} GUI tests to run")
        return 1
    if skipped:
        print("FAIL: GUI tests were skipped (is PySide6 or a Qt library missing?)")
        return 1
    if failed:
        print("FAIL: GUI tests failed")
        return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
