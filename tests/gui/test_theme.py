"""Design tokens: values from the brief, readable contrast, live theme switch."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtGui import QColor, QPalette  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from tidemark.gui import theme  # noqa: E402
from tidemark.gui.theme import DARK, LIGHT, build_qss, contrast_pairs  # noqa: E402


@pytest.fixture
def themed(qapp, monkeypatch: pytest.MonkeyPatch):
    yield qapp
    monkeypatch.delenv(theme.ENV_OVERRIDE, raising=False)
    qapp.setStyleSheet("")
    theme._active = LIGHT  # noqa: SLF001


def test_tokens_match_the_design_brief() -> None:
    assert (DARK.bg, DARK.panel) == ("#0F172A", "#1E293B")
    assert (LIGHT.bg, LIGHT.panel) == ("#F4F7FA", "#FFFFFF")
    assert DARK.accent == LIGHT.accent == "#0D9488"


@pytest.mark.parametrize("tokens", [LIGHT, DARK], ids=lambda t: t.name)
def test_every_colour_pair_meets_its_contrast_minimum(tokens) -> None:
    failures = [
        f"{label}: {theme.contrast_ratio(fg, bg):.2f} < {minimum}"
        for label, fg, bg, minimum in contrast_pairs(tokens)
        if theme.contrast_ratio(fg, bg) < minimum
    ]
    assert not failures, failures


@pytest.mark.parametrize("tokens", [LIGHT, DARK], ids=lambda t: t.name)
def test_stylesheet_has_no_unfilled_placeholders(tokens, qapp) -> None:
    qss = build_qss(tokens)
    assert "$" not in qss
    assert tokens.accent_fill in qss


def test_env_override_selects_scheme_and_palette(themed, monkeypatch) -> None:
    monkeypatch.setenv(theme.ENV_OVERRIDE, "dark")
    theme.apply_theme(themed)
    assert theme.active_tokens() is DARK
    assert themed.palette().color(QPalette.ColorRole.Window) == QColor(DARK.bg)
    monkeypatch.setenv(theme.ENV_OVERRIDE, "light")
    theme.apply_theme(themed)
    assert theme.active_tokens() is LIGHT
    assert themed.palette().color(QPalette.ColorRole.Window) == QColor(LIGHT.bg)


def test_applying_a_theme_notifies_listeners(themed, monkeypatch) -> None:
    seen: list[int] = []
    theme.notifier().changed.connect(lambda: seen.append(1))
    monkeypatch.setenv(theme.ENV_OVERRIDE, "dark")
    theme.apply_theme(themed)
    assert seen


def test_bound_icons_follow_the_theme(themed, monkeypatch, qtbot) -> None:
    from PySide6.QtWidgets import QPushButton

    from tidemark.gui.icons import bind_icon

    monkeypatch.setenv(theme.ENV_OVERRIDE, "light")
    theme.apply_theme(themed)
    button = QPushButton()
    qtbot.addWidget(button)
    bind_icon(button, "plus", "text")
    before = button.icon().pixmap(20, 20).toImage()
    monkeypatch.setenv(theme.ENV_OVERRIDE, "dark")
    theme.apply_theme(themed)
    assert button.icon().pixmap(20, 20).toImage() != before


def test_diff_colours_follow_the_active_theme(themed, monkeypatch) -> None:
    monkeypatch.setenv(theme.ENV_OVERRIDE, "dark")
    theme.apply_theme(themed)
    dark_add, _ = theme.diff_colors(QApplication.instance())
    monkeypatch.setenv(theme.ENV_OVERRIDE, "light")
    theme.apply_theme(themed)
    light_add, _ = theme.diff_colors(QApplication.instance())
    assert dark_add.lightness() < light_add.lightness()


def test_every_icon_renders(qapp) -> None:
    from tidemark.gui import icons

    for name in icons.names():
        assert not icons.pixmap(name, "#000000", 20).isNull(), name
    assert not icons.logo_pixmap(36).isNull()
