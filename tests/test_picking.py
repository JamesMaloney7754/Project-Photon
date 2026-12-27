"""Picking a star: a visible button, a prompt, Esc to cancel and a cutout."""

from __future__ import annotations

import logging

import numpy as np
import pytest

pytest.importorskip("pytestqt")

from astropy.io import fits  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from photon.ui.main_window import MainWindow  # noqa: E402
from photon.ui.star_cutout import cutout_pixels  # noqa: E402
from photon.ui.theme import Colors, apply_theme  # noqa: E402
from tests.test_tracking import STARS, _frame  # noqa: E402


@pytest.fixture()
def window(qtbot, monkeypatch):
    monkeypatch.setattr(MainWindow, "_check_solver_installation", lambda self: None)
    apply_theme(QApplication.instance())
    win = MainWindow()
    qtbot.addWidget(win)
    win.resize(1280, 800)
    win.show()
    win.session.image_stack = np.array([_frame(seed=1)])
    win.session.headers = [fits.Header()]
    win._show_frame(0)
    yield win
    logging.getLogger("photon").removeHandler(win._status_handler)
    QApplication.instance().setStyleSheet("")


def test_select_target_is_painted_as_a_button(window, qtbot) -> None:
    button = window._star_table._select_target_btn
    qtbot.wait(500)  # launch fade
    image = button.grab().toImage()
    assert image.pixelColor(10, image.height() // 2).name() == Colors.ACCENT
    assert button.height() >= 40


def test_prompt_then_escape_cancels(window, qtbot) -> None:
    window._star_table._select_target_btn.click()
    assert window._canvas._hint.isVisible()
    assert "Click a star" in window._canvas._hint.text()
    window.activateWindow()
    qtbot.keyClick(window, Qt.Key.Key_Escape)
    assert window._canvas._interaction_mode == "none"
    assert not window._canvas._hint.isVisible()
    assert not window._star_table._select_target_btn.isChecked()


def test_miss_keeps_picking_and_hit_shows_cutout(window) -> None:
    window._set_picking("select_target")
    window._on_star_clicked(5.0, 5.0)  # empty sky
    assert window._canvas._interaction_mode == "select_target"
    assert window.session.target_xy is None
    window._on_star_clicked(*STARS[1])
    assert window._canvas._interaction_mode == "none"
    assert window._star_table._cutout.isVisible()


def test_add_comparison_button_picks_a_comparison(window) -> None:
    window._star_table._add_comp_btn.click()
    window._on_star_clicked(*STARS[1])
    assert len(window.session.comparison_xys) == 1


def test_cutout_is_centred_and_the_right_way_up() -> None:
    image = np.zeros((100, 100))
    image[60, 40] = 100.0  # (x=40, y=60)
    image[70, 40] = 50.0   # 10 px higher on screen
    crop = cutout_pixels(image, (40.0, 60.0), half=18)
    assert crop.shape == (37, 37)
    assert crop[18, 18] == 255
    assert crop[8, 18] > 0 and crop[28, 18] == 0
