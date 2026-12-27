"""Ranked list of candidate variables and transits, with thumbnail light curves."""

from __future__ import annotations

import numpy as np
from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from photon.core.variability import Candidate, SearchResult
from photon.ui.theme import Colors

_SHOWN = 100
_HEADERS = ["#", "Light curve", "x, y", "Looks like", "Score", "Dip (mmag)",
            "Length (h)", "Scatter ×", "Catalog match"]
_HELP = (
    "Candidates, not detections. Score: how far above a typical star of this field the "
    "best box-shaped dip, or the excess scatter, stands; reduced for blends and for "
    "curves that follow drift, sky or airmass. Scatter × compares with stars of the "
    "same brightness. Click a row to select that star as the target."
)


class Sparkline(QWidget):
    """A light curve in miniature; brighter is up."""

    def __init__(self, hours: np.ndarray, curve: np.ndarray, parent: QWidget | None = None):
        super().__init__(parent)
        x = np.where(np.isfinite(hours), hours, np.arange(len(curve)))
        good = np.isfinite(curve)
        self._x, self._y = x[good], curve[good]
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, _event: object) -> None:  # type: ignore[override]
        if self._y.size < 2:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(Colors.AMBER))
        low, high = np.percentile(self._y, [1, 99])
        low, high = min(low, -0.01), max(high, 0.01)
        span_x = max(float(self._x.max() - self._x.min()), 1e-9)
        width, height = self.width() - 6, self.height() - 6
        for x, y in zip(self._x, self._y):
            px = 3 + width * (x - self._x.min()) / span_x
            py = 3 + height * (np.clip(y, low, high) - low) / (high - low)
            painter.drawEllipse(QPointF(px, py), 1.2, 1.2)
        painter.end()


class VariabilityDialog(QDialog):
    """Show a :class:`~photon.core.variability.SearchResult`.

    Signals
    -------
    star_chosen : Signal(float, float)
        Anchor-frame pixel position of the clicked row.
    """

    star_chosen: Signal = Signal(float, float)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Candidate variables and transits")
        self.resize(900, 520)
        layout = QVBoxLayout(self)

        intro = QLabel(_HELP)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.table = QTableWidget(0, len(_HEADERS))
        self.table.setHorizontalHeaderLabels(_HEADERS)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(len(_HEADERS) - 1, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(1, 200)
        self.table.cellClicked.connect(self._on_clicked)
        layout.addWidget(self.table, 1)

        self.notes = QLabel()
        self.notes.setWordWrap(True)
        self.notes.setStyleSheet(f"color: {Colors.WARNING};")
        layout.addWidget(self.notes)
        self._rows: list[Candidate] = []

    def show_result(self, result: SearchResult) -> None:
        """Fill the table: the top of the ranking plus every catalog match."""
        ranked = [
            (rank, c) for rank, c in enumerate(result.candidates, start=1)
            if rank <= _SHOWN or c.match
        ]
        self._rows = [c for _, c in ranked]
        self.table.setRowCount(0)
        self.table.setRowCount(len(ranked))
        for row, (rank, c) in enumerate(ranked):
            has_dip = c.depth > 0
            cells = [
                str(rank), "", f"{c.x:.0f}, {c.y:.0f}", c.kind, f"{c.score:.1f}",
                f"{c.depth * 1000:.0f}" if has_dip else "—",
                f"{c.duration_h:.1f}" if has_dip else "—",
                f"{c.excess:.1f}", c.match or "—",
            ]
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.table.setItem(row, column, item)
            self.table.setCellWidget(row, 1, Sparkline(result.hours, c.curve))
            self.table.setRowHeight(row, 44)
        summary = (
            f"{len(result.candidates)} usable stars of {result.n_detected} detected "
            "(in frame throughout, unsaturated, bright enough)."
        )
        self.notes.setText("  ".join([summary] + result.notes))

    def _on_clicked(self, row: int, _column: int) -> None:
        candidate = self._rows[row]
        self.star_chosen.emit(candidate.x, candidate.y)
