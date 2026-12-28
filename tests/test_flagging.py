"""Flagging and unflagging points on the light curve."""

from __future__ import annotations

import logging

import numpy as np
import pytest

pytest.importorskip("pytestqt")

from matplotlib.backend_bases import MouseButton, MouseEvent  # noqa: E402

from photon.core.photometry import build_light_curve  # noqa: E402
from photon.ui.main_window import MainWindow  # noqa: E402


@pytest.fixture()
def window(qtbot, monkeypatch):
    monkeypatch.setattr(MainWindow, "_check_solver_installation", lambda self: None)
    win = MainWindow()
    qtbot.addWidget(win)
    yield win
    logging.getLogger("photon").removeHandler(win._status_handler)


def _show(window) -> object:
    mags = np.array([0.0, 0.001, 0.2, -0.001, 0.0])
    hot = ["", "", "hot pixels move this point by -200 mmag", "", ""]
    table = build_light_curve(mags, None, hot_reasons=hot)
    window.session.image_stack = np.zeros((5, 4, 4))
    window._on_photometry_complete(
        {"photometry": {"hot_reasons": hot, "scatter": 0.0}, "light_curve": table}
    )
    return table


def _click(window, row: int) -> None:
    panel = window._lc_panel
    panel._mpl_canvas.draw()
    table = panel._light_curve
    x, y = panel._ax.transData.transform((row, table["mag"][row]))
    event = MouseEvent("button_press_event", panel._mpl_canvas, x, y, MouseButton.LEFT)
    panel._mpl_canvas.callbacks.process("button_press_event", event)


def test_hot_pixel_frame_can_be_unflagged_and_flagged_again(window) -> None:
    table = _show(window)
    assert table["flagged"][2]
    assert "1 frame(s) flagged for hot pixels" in window._bottom._status_lbl.toolTip()
    assert "1 left out" in window._lc_panel._hot_lbl.text()
    before = window._lc_panel._rms_lbl.text()

    _click(window, 2)
    assert not table["flagged"][2]
    assert window.session.unflagged_frames == {2}
    assert window._lc_panel._rms_lbl.text() != before
    assert "unflagged" in window._bottom._status_lbl.toolTip()

    _click(window, 2)
    assert table["flagged"][2]
    assert window.session.unflagged_frames == set()


def test_unflag_all_is_remembered(window) -> None:
    table = _show(window)
    window._lc_panel._unflag_all()
    assert not any(table["flagged"])
    assert window.session.unflagged_frames == {2}
