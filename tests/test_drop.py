"""Dropping a folder finds FITS files whatever the case of the extension."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl  # noqa: E402
from PySide6.QtGui import QDropEvent  # noqa: E402

from photon.ui.fits_canvas import FitsCanvas  # noqa: E402


def test_folder_drop_includes_uppercase_extensions(qtbot, tmp_path: Path) -> None:
    for name in ("a.FITS", "b.fit", "c.Fits", "notes.txt"):
        (tmp_path / name).touch()
    canvas = FitsCanvas()
    qtbot.addWidget(canvas)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(tmp_path))])
    event = QDropEvent(
        QPointF(1, 1), Qt.DropAction.CopyAction, mime,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    with qtbot.waitSignal(canvas.files_dropped) as blocker:
        canvas.dropEvent(event)
    assert [p.name for p in blocker.args[0]] == ["a.FITS", "b.fit", "c.Fits"]
