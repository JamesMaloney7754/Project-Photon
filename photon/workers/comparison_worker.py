"""Worker that picks comparison stars usable on every frame."""

from __future__ import annotations

from photon.core.tracking import screen_comparisons
from photon.workers.base_worker import BaseWorker


class ComparisonWorker(BaseWorker):
    """Run :func:`photon.core.tracking.screen_comparisons` off the main thread."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__()
        self._args = args
        self._kwargs = kwargs

    def execute(self) -> object:
        return screen_comparisons(*self._args, **self._kwargs)
