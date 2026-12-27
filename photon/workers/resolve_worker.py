"""Worker that looks an object name up in SIMBAD."""

from __future__ import annotations

from photon.core.coordinates import resolve_name
from photon.workers.base_worker import BaseWorker


class ResolveNameWorker(BaseWorker):
    """``signals.result`` carries ``(SkyCoord, main_id)``; failures go to ``error``."""

    def __init__(self, name: str) -> None:
        super().__init__()
        self._name = name

    def execute(self) -> object:
        return resolve_name(self._name)
