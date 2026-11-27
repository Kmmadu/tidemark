"""No ``getpass``, no ``InteractivePassphraseProvider``, no ``input()`` in GUI code.

The frozen rule is: workers never prompt, the GUI unlocks on the GUI thread
with a masked QInputDialog. That is checked here with an AST walk over
every ``.py`` file under ``tidemark/gui/``. Docstrings, comments and
strings are not inspected: a comment that says "no getpass" is not the bug.
An actual ``import getpass`` is.

This test reads source only. It does not import any of the modules it
walks, does not construct a QApplication, and needs no PySide6 skip — it
runs in CI with the rest.
"""

from __future__ import annotations

import ast
from pathlib import Path

_GUI_ROOT = Path(__file__).resolve().parents[2] / "tidemark" / "gui"


def _iter_gui_files() -> list[Path]:
    return sorted(_GUI_ROOT.rglob("*.py"))


def _walk_module(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _format_finding(path: Path, node: ast.AST, what: str) -> str:
    line = getattr(node, "lineno", "?")
    return f"{path}:{line}: {what}"


def test_no_getpass_imports() -> None:
    findings: list[str] = []
    for path in _iter_gui_files():
        tree = _walk_module(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "getpass":
                        findings.append(
                            _format_finding(path, node, "import getpass")
                        )
            elif isinstance(node, ast.ImportFrom):
                if node.module == "getpass":
                    findings.append(
                        _format_finding(
                            path, node,
                            f"from getpass import "
                            f"{', '.join(a.name for a in node.names)}",
                        )
                    )
    assert not findings, (
        "GUI must not import getpass. Findings:\n" + "\n".join(findings)
    )


def test_no_interactive_passphrase_provider_reference() -> None:
    findings: list[str] = []
    for path in _iter_gui_files():
        tree = _walk_module(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                if node.id == "InteractivePassphraseProvider":
                    findings.append(
                        _format_finding(path, node, f"Name {node.id!r}")
                    )
            elif isinstance(node, ast.Attribute):
                if node.attr == "InteractivePassphraseProvider":
                    findings.append(
                        _format_finding(path, node, f"Attribute .{node.attr}")
                    )
            elif isinstance(node, ast.alias):
                if node.name == "InteractivePassphraseProvider":
                    findings.append(
                        _format_finding(
                            path, node,
                            f"import alias {node.name!r}",
                        )
                    )
                elif node.asname == "InteractivePassphraseProvider":
                    findings.append(
                        _format_finding(
                            path, node,
                            f"import alias '... as {node.asname}'",
                        )
                    )
    assert not findings, (
        "GUI must not reference InteractivePassphraseProvider. Findings:\n"
        + "\n".join(findings)
    )


def test_no_builtin_input_calls() -> None:
    findings: list[str] = []
    for path in _iter_gui_files():
        tree = _walk_module(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == "input":
                    findings.append(
                        _format_finding(path, node, "input(...) call")
                    )
    assert not findings, (
        "GUI must not call builtin input(...); prompts belong on a QDialog. "
        "Findings:\n" + "\n".join(findings)
    )


def test_gui_root_exists() -> None:
    """Sanity: the path resolution in this file works. If tidemark/gui/
    ever moves, this fails with a clear message rather than an empty walk
    and three vacuous passes."""
    assert _GUI_ROOT.is_dir(), f"{_GUI_ROOT} is not a directory"
    files = _iter_gui_files()
    assert len(files) > 5, f"expected many GUI files under {_GUI_ROOT}, got {files}"
