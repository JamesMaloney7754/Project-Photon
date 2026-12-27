"""Worker results must arrive even after the pool has deleted the worker."""

from __future__ import annotations

import pytest

pytest.importorskip("pytestqt")

from PySide6.QtCore import QThreadPool  # noqa: E402

from photon.workers.base_worker import BaseWorker  # noqa: E402


class _Answer(BaseWorker):
    def execute(self) -> int:
        return 42


def test_lambda_receives_result_after_worker_is_gone(qtbot) -> None:
    received: list[int] = []

    def dispatch() -> None:
        worker = _Answer()
        worker.signals.result.connect(lambda value: received.append(value))
        QThreadPool.globalInstance().start(worker)

    dispatch()
    QThreadPool.globalInstance().waitForDone()  # worker finishes before events run
    qtbot.waitUntil(lambda: received == [42], timeout=2000)
