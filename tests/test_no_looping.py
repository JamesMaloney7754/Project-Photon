"""Looping animations lag over remote desktop: an idle window must have none."""

from __future__ import annotations

import logging

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import QAbstractAnimation, QTimer  # noqa: E402

from photon.ui.main_window import MainWindow  # noqa: E402


def test_idle_window_has_no_running_timers_or_animations(qtbot, monkeypatch) -> None:
    monkeypatch.setattr(MainWindow, "_check_solver_installation", lambda self: None)
    window = MainWindow()
    qtbot.addWidget(window)
    window.show()
    qtbot.wait(800)
    running = [
        a for a in window.findChildren(QAbstractAnimation)
        if a.state() == QAbstractAnimation.State.Running
    ]
    repeating = [t for t in window.findChildren(QTimer) if t.isActive() and not t.isSingleShot()]
    logging.getLogger("photon").removeHandler(window._status_handler)
    assert running == [] and repeating == []
