"""Dialog for choosing a star by pixel position, RA/Dec or object name."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from photon.ui.theme import Colors, make_transparent

PIXEL, RADEC, NAME = "pixel", "radec", "name"


class CoordinateDialog(QDialog):
    """Collect a position; the window resolves it and reports back.

    Signals
    -------
    submitted : Signal(str, str, str, str)
        ``(kind, first, second, mode)`` where *kind* is ``"pixel"``,
        ``"radec"`` or ``"name"`` and *mode* is ``"select_target"`` or
        ``"select_comparison"``.
    """

    submitted: Signal = Signal(str, str, str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Select by coordinates")
        self.setMinimumWidth(360)
        layout = QVBoxLayout(self)

        form = QFormLayout()
        self.role = QComboBox()
        self.role.addItem("Target", "select_target")
        self.role.addItem("Comparison", "select_comparison")
        form.addRow("Select as", self.role)
        self.kind = QComboBox()
        for label, key in (("Pixel X, Y", PIXEL), ("RA / Dec", RADEC), ("Object name", NAME)):
            self.kind.addItem(label, key)
        form.addRow("Using", self.kind)
        layout.addLayout(form)

        self._pages = QStackedWidget()
        self.x_edit, self.y_edit = self._page(
            ("X (0 = left)", "423"), ("Y (0 = bottom)", "286")
        )
        self.ra_edit, self.dec_edit = self._page(
            ("RA", "02:04:10.3  or  31.0428"), ("Dec", "+46:41:16  or  46.6879")
        )
        (self.name_edit,) = self._page(("Name", "HAT-P-32"))
        layout.addWidget(self._pages)
        self.kind.currentIndexChanged.connect(self._pages.setCurrentIndex)

        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setStyleSheet(f"color: {Colors.WARNING};")
        layout.addWidget(self.message)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.setFlat(True)
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        buttons.addWidget(close)
        self.select_button = QPushButton("Select")
        self.select_button.setDefault(True)
        self.select_button.clicked.connect(self._submit)
        buttons.addWidget(self.select_button)
        layout.addLayout(buttons)

    def _page(self, *fields: tuple[str, str]) -> list[QLineEdit]:
        page = QWidget()
        make_transparent(page)
        form = QFormLayout(page)
        form.setContentsMargins(0, 0, 0, 0)
        form.setAlignment(Qt.AlignmentFlag.AlignTop)
        edits = []
        for label, placeholder in fields:
            edit = QLineEdit()
            edit.setPlaceholderText(placeholder)
            form.addRow(label, edit)
            edits.append(edit)
        self._pages.addWidget(page)
        return edits

    def _submit(self) -> None:
        kind = self.kind.currentData()
        first, second = {
            PIXEL: (self.x_edit.text(), self.y_edit.text()),
            RADEC: (self.ra_edit.text(), self.dec_edit.text()),
            NAME: (self.name_edit.text(), ""),
        }[kind]
        self.message.clear()
        self.submitted.emit(kind, first, second, self.role.currentData())

    def set_busy(self, busy: bool) -> None:
        self.select_button.setEnabled(not busy)
        if busy:
            self.message.setText("Looking the name up in SIMBAD…")
