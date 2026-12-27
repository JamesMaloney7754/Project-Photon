"""Canvas overlays follow the stars when frames are scrubbed."""

from __future__ import annotations

import logging

import numpy as np
import pytest

pytest.importorskip("pytestqt")

from astropy.io import fits  # noqa: E402

from photon.core.tracking import align_stack  # noqa: E402
from photon.ui.main_window import MainWindow  # noqa: E402
from tests.test_tracking import MOTIONS, STARS, _frame, _move  # noqa: E402


def test_overlays_follow_stars(qtbot, monkeypatch) -> None:
    monkeypatch.setattr(MainWindow, "_check_solver_installation", lambda self: None)
    window = MainWindow()
    qtbot.addWidget(window)
    stack = np.array([_frame(*m, seed=i) for i, m in enumerate(MOTIONS)])
    window.session.image_stack = stack
    window.session.headers = [fits.Header()] * len(stack)
    window.session.alignment = align_stack(stack, fwhm=3.5)

    # Click the target on frame 1; it is stored in frame 1 pixels.
    window._show_frame(1)
    window._canvas.set_interaction_mode("select_target")
    x, y = _move(STARS[1:2], *MOTIONS[1])[0]
    window._on_star_clicked(x + 1.0, y - 1.0)
    assert window.session.reference_frame == 1

    for index, motion in enumerate(MOTIONS):
        window._show_frame(index)
        shown = window._positions_on_frame(index)[0]
        np.testing.assert_allclose(shown, _move(STARS[1:2], *motion)[0], atol=1.0)
    logging.getLogger("photon").removeHandler(window._status_handler)
