"""A zoomed view of the chosen star, so a wrong pick is easy to see."""

from __future__ import annotations

import numpy as np
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QWidget

from photon.ui.theme import Colors, make_transparent
from photon.utils.stretch import stretch_image

_HALF = 18    # pixels either side of the star
_SIZE = 111   # on-screen size: 3x the 37-pixel crop


def cutout_pixels(image: np.ndarray, xy: tuple[float, float], half: int = _HALF) -> np.ndarray:
    """Return a ``(2*half+1)`` square 8-bit crop centred on *xy*, padded at edges.

    Row 0 is the top of the picture (the image origin is bottom-left).
    """
    x, y = int(round(xy[0])), int(round(xy[1]))
    padded = np.pad(image.astype(float), half, constant_values=float(np.median(image)))
    x = int(np.clip(x, 0, image.shape[1] - 1))
    y = int(np.clip(y, 0, image.shape[0] - 1))
    crop = padded[y: y + 2 * half + 1, x: x + 2 * half + 1]
    shown = np.asarray(stretch_image(crop, stretch="asinh"), dtype=float)
    low, high = float(shown.min()), float(shown.max())
    scaled = (shown - low) / (high - low) if high > low else np.zeros_like(shown)
    return np.flipud((scaled * 255).astype(np.uint8)).copy()


class StarCutout(QWidget):
    """The crop, with marks around the centre, and a caption."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        make_transparent(self)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._picture = QLabel()
        self._picture.setFixedSize(_SIZE, _SIZE)
        self._caption = QLabel()
        self._caption.setWordWrap(True)
        layout.addWidget(self._picture)
        layout.addWidget(self._caption, 1)
        self.setVisible(False)

    def show_star(self, image: np.ndarray, xy: tuple[float, float], title: str) -> None:
        pixels = cutout_pixels(image, xy)
        side = pixels.shape[0]
        frame = QImage(pixels.data, side, side, side, QImage.Format.Format_Grayscale8)
        pixmap = QPixmap.fromImage(frame.copy()).scaled(_SIZE, _SIZE)

        painter = QPainter(pixmap)
        painter.setPen(QPen(QColor(Colors.AMBER), 1))
        mid, gap, arm = _SIZE // 2, 12, 12
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            painter.drawLine(
                mid + dx * gap, mid + dy * gap, mid + dx * (gap + arm), mid + dy * (gap + arm)
            )
        painter.setPen(QColor(Colors.BORDER_2))
        painter.drawRect(QRect(0, 0, _SIZE - 1, _SIZE - 1))
        painter.end()

        self._picture.setPixmap(pixmap)
        self._picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._caption.setText(f"{title}\n({xy[0]:.1f}, {xy[1]:.1f})")
        self.setVisible(True)

    def clear(self) -> None:
        self._picture.clear()
        self._caption.clear()
        self.setVisible(False)
