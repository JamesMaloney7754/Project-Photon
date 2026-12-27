"""Worker that matches every frame of a sequence by its star patterns."""

from __future__ import annotations

import numpy as np
from PySide6.QtCore import QObject, Signal

from photon.core.tracking import align_stack
from photon.workers.base_worker import BaseWorker


class _Progress(QObject):
    changed = Signal(int, int)


class AlignmentWorker(BaseWorker):
    """Run :func:`photon.core.tracking.align_stack` off the main thread.

    ``signals.result`` carries the :class:`~photon.core.tracking.Alignment`;
    ``progress.changed`` carries ``(frames_done, frames_total)``.
    """

    def __init__(self, stack: np.ndarray, fwhm: float, threshold_sigma: float) -> None:
        super().__init__()
        self.progress = _Progress()
        self._stack = stack
        self._fwhm = fwhm
        self._threshold_sigma = threshold_sigma

    def execute(self) -> object:
        return align_stack(
            self._stack,
            fwhm=self._fwhm,
            threshold_sigma=self._threshold_sigma,
            progress=self.progress.changed.emit,
        )
