"""The light curve x-axis and the warning shown when times cannot be read."""

from __future__ import annotations

import logging

import numpy as np
import pytest

pytest.importorskip("pytestqt")

from astropy.io import fits  # noqa: E402

from photon.core.photometry import build_light_curve  # noqa: E402
from photon.ui.main_window import MainWindow  # noqa: E402


@pytest.fixture()
def window(qtbot, monkeypatch):
    monkeypatch.setattr(MainWindow, "_check_solver_installation", lambda self: None)
    win = MainWindow()
    qtbot.addWidget(win)
    yield win
    logging.getLogger("photon").removeHandler(win._status_handler)


def test_axis_is_utc_when_times_parse(window) -> None:
    window.session.headers = [
        fits.Header({"DATE-OBS": f"2017-12-19T18:0{i}:00-0700", "EXPTIME": 60.0})
        for i in range(3)
    ]
    table = build_light_curve(np.zeros(3), window._read_times())
    window._lc_panel.update_light_curve(table, window._time_note)
    assert window._lc_panel._ax.get_xlabel() == "Time (UTC)"
    assert window._time_note == ""


def test_unreadable_times_warn_and_use_frame_number(window) -> None:
    window.session.headers = [fits.Header({"DATE-OBS": "not a date"})] * 3
    times = window._read_times()
    assert times is None
    assert "frame number" in window._bottom._status_lbl.toolTip()
    window._lc_panel.update_light_curve(build_light_curve(np.zeros(3), times), window._time_note)
    assert window._lc_panel._ax.get_xlabel() == "Frame number"
