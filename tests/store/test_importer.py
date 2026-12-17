"""``import_legacy_yaml``: names and fields are validated at the file boundary.

Callers (CLI and GUI) catch ``ImportError_`` only, so every bad input must
surface as that, with a message that points at the YAML file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tidemark.store.db import Database, migrate
from tidemark.store.importer import ImportError_, import_legacy_yaml
from tidemark.store.repositories import DeviceRepo


def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "t.db")
    migrate(db)
    return db


def _yaml(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "devices.yaml"
    p.write_text(body, encoding="utf-8")
    return p


def test_import_ok(tmp_path: Path) -> None:
    db = _db(tmp_path)
    p = _yaml(
        tmp_path,
        "devices:\n  - {name: core-1, host: 10.0.0.1, device_type: cisco_ios}\n",
    )
    out = import_legacy_yaml(p, DeviceRepo(db))
    assert [d.name for d in out] == ["core-1"]
    assert out[0].credential_ref == "default"
    db.close()


@pytest.mark.parametrize("name", ["..", ".", ".hidden", "a/b", "a b"])
def test_import_rejects_unsafe_names_as_import_error(tmp_path: Path, name: str) -> None:
    db = _db(tmp_path)
    p = _yaml(
        tmp_path,
        f"devices:\n  - {{name: '{name}', host: 10.0.0.1, device_type: cisco_ios}}\n",
    )
    with pytest.raises(ImportError_, match="invalid device name"):
        import_legacy_yaml(p, DeviceRepo(db))
    assert DeviceRepo(db).list() == []
    db.close()


def test_import_rejects_a_trailing_newline_in_the_name(tmp_path: Path) -> None:
    db = _db(tmp_path)
    p = _yaml(
        tmp_path,
        'devices:\n  - {name: "r1\\n", host: 10.0.0.1, device_type: cisco_ios}\n',
    )
    with pytest.raises(ImportError_, match="invalid device name"):
        import_legacy_yaml(p, DeviceRepo(db))
    db.close()


def test_import_bad_port_is_an_import_error(tmp_path: Path) -> None:
    db = _db(tmp_path)
    p = _yaml(
        tmp_path,
        "devices:\n  - {name: r1, host: 10.0.0.1, port: abc, device_type: cisco_ios}\n",
    )
    with pytest.raises(ImportError_, match="invalid port"):
        import_legacy_yaml(p, DeviceRepo(db))
    db.close()


def test_import_out_of_range_port_is_an_import_error(tmp_path: Path) -> None:
    db = _db(tmp_path)
    p = _yaml(
        tmp_path,
        "devices:\n  - {name: r1, host: 10.0.0.1, port: 70000, device_type: cisco_ios}\n",
    )
    with pytest.raises(ImportError_, match="out of range"):
        import_legacy_yaml(p, DeviceRepo(db))
    db.close()
