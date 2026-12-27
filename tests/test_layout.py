"""Values are never cut off, rows stay dark, and small screens fit."""

from __future__ import annotations

import logging

import numpy as np
import pytest

pytest.importorskip("pytestqt")

from PySide6.QtGui import QColor, QFontMetrics, QPalette  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from photon.ui.main_window import MainWindow  # noqa: E402
from photon.ui.theme import Colors, apply_theme  # noqa: E402


@pytest.fixture()
def window(qtbot, monkeypatch):
    monkeypatch.setattr(MainWindow, "_check_solver_installation", lambda self: None)
    app = QApplication.instance()
    light = QPalette(QColor("white"))
    app.setPalette(light)  # as on a Windows PC in light mode
    apply_theme(app)
    win = MainWindow()
    qtbot.addWidget(win)
    win.show()
    yield win
    logging.getLogger("photon").removeHandler(win._status_handler)
    app.setStyleSheet("")


@pytest.mark.parametrize("size", [(960, 600), (1280, 720), (1920, 1080)])
def test_solution_values_fit(window, qtbot, size: tuple[int, int]) -> None:
    window.resize(*size)
    pane = window._metrics_pane
    pane.update_wcs("02h04m10.28s", "+46°41'16.2\"", "5.210 ″/px")
    qtbot.wait(50)
    assert (window.width(), window.height()) == size
    for stat in (pane._ra_stat, pane._dec_stat, pane._scale_stat):
        width = QFontMetrics(stat.value_font()).horizontalAdvance(stat._value)
        assert width <= stat.width() - 12, (stat._value, width, stat.width())


def test_table_rows_are_dark_under_a_light_system_theme(window, qtbot) -> None:
    window._star_table.set_target((1.0, 2.0))
    window._star_table.set_comparisons([(3.0, 4.0), (5.0, 6.0), (7.0, 8.0)])
    qtbot.wait(500)
    table = window._star_table._table
    image = table.viewport().grab().toImage()
    for row in range(table.rowCount()):
        y = table.rowViewportPosition(row) + 3
        assert image.pixelColor(image.width() - 5, y).lightness() < 80, row
    assert QApplication.instance().palette().color(QPalette.ColorRole.Base).name() == Colors.BG_PANEL


def test_star_table_stays_usable_on_a_short_window(window, qtbot) -> None:
    window.resize(960, 600)
    window._star_table.set_target((1.0, 2.0))
    window._star_table.set_comparisons([(3.0, 4.0), (5.0, 6.0), (7.0, 8.0)])
    qtbot.wait(50)
    assert window._star_table._table.viewport().height() >= 4 * 28


@pytest.mark.parametrize("size", [(960, 600), (1280, 720)])
def test_main_actions_are_always_in_view(window, qtbot, size: tuple[int, int]) -> None:
    window.resize(*size)
    window._star_table.show_cutout(np.zeros((50, 50)), (25.0, 25.0), "Target")
    qtbot.wait(50)
    for button in (window._star_table._run_btn, window._star_table._search_btn):
        assert button.visibleRegion().boundingRect().height() == button.height()


def test_fit_button_has_room_for_its_label(window) -> None:
    button = window._canvas._fit_btn
    button.ensurePolished()
    assert button.sizeHint().width() <= 36
