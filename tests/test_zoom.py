"""Scroll-to-zoom, driven by real QWheelEvents on the inner matplotlib canvas."""

from __future__ import annotations

import numpy as np
import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QWheelEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from photon.ui.fits_canvas import FitsCanvas  # noqa: E402


@pytest.fixture()
def canvas(qtbot) -> FitsCanvas:
    widget = FitsCanvas()
    qtbot.addWidget(widget)
    widget.resize(600, 500)
    widget.show()
    widget.display_frame(np.random.default_rng(0).normal(100, 5, (500, 650)))
    qtbot.wait(250)  # let the resize debounce run
    widget._mpl_canvas.draw()
    return widget


def _wheel(canvas: FitsCanvas, at: tuple[float, float], angle: int = 0, pixels: int = 0) -> None:
    """Send a wheel event with the cursor over data position *at*."""
    inner = canvas._mpl_canvas
    x, y = canvas._ax.transData.transform(at)
    ratio = inner.devicePixelRatioF()
    position = QPointF(x / ratio, inner.height() - y / ratio)
    event = QWheelEvent(
        position, inner.mapToGlobal(position), QPoint(0, pixels), QPoint(0, angle),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False,
    )
    QApplication.sendEvent(inner, event)


def _width(canvas: FitsCanvas) -> float:
    left, right = canvas._ax.get_xlim()
    return right - left


def _fraction(canvas: FitsCanvas, at: tuple[float, float]) -> list[float]:
    return list(canvas._ax.transAxes.inverted().transform(canvas._ax.transData.transform(at)))


def test_one_notch_zooms_15_percent_toward_the_cursor(canvas: FitsCanvas) -> None:
    point = (200.0, 150.0)
    width, before = _width(canvas), _fraction(canvas, point)
    _wheel(canvas, point, angle=120)
    canvas._mpl_canvas.draw()
    assert _width(canvas) == pytest.approx(width / 1.15)
    assert _fraction(canvas, point) == pytest.approx(before, abs=0.01)
    _wheel(canvas, point, angle=-120)
    assert _width(canvas) == pytest.approx(width)


def test_zoom_is_clamped(canvas: FitsCanvas) -> None:
    for _ in range(40):
        _wheel(canvas, (325.0, 250.0), angle=120)
    assert canvas._zoom_level == 8.0
    for _ in range(60):
        _wheel(canvas, (325.0, 250.0), angle=-120)
    assert canvas._zoom_level == 0.8


def test_a_fast_trackpad_swipe_does_not_zoom_wildly(canvas: FitsCanvas) -> None:
    _wheel(canvas, (325.0, 250.0), angle=2400, pixels=900)
    assert canvas._zoom_level == pytest.approx(1.15)
    _wheel(canvas, (325.0, 250.0), angle=24, pixels=6)
    assert canvas._zoom_level == pytest.approx(1.15**1.1)
