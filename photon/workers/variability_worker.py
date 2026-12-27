"""Worker for the candidate search and its catalog cross-match."""

from __future__ import annotations

import logging

import numpy as np
from PySide6.QtCore import QObject, Signal

from photon.core.tracking import Alignment
from photon.core.variability import SearchResult, cross_match, search_variables
from photon.workers.base_worker import BaseWorker

logger = logging.getLogger(__name__)


class _Progress(QObject):
    changed = Signal(int, int)


def add_catalog_matches(
    result: SearchResult,
    alignment: Alignment,
    image_shape: tuple[int, int],
    wcs: object,
    wcs_frame: int,
) -> None:
    """Fill in ``Candidate.match`` from VSX and the NASA Exoplanet Archive."""
    from astropy.wcs.utils import proj_plane_pixel_scales

    from photon.core.catalog import query_exoplanets, query_vsx

    if wcs is None:
        result.notes.append("No plate solution, so candidates are not matched to catalogs.")
        return
    xy = np.array([(c.x, c.y) for c in result.candidates])
    moved = alignment.transform(xy, result.anchor, wcs_frame)
    if moved is None:
        result.notes.append("The solved frame is not matched, so there is no catalog match.")
        return

    height, width = image_shape
    scale = float(np.mean(proj_plane_pixel_scales(wcs))) * 3600.0  # arcsec per px
    centre = wcs.pixel_to_world(width / 2, height / 2)
    radius = 0.5 * float(np.hypot(width, height)) * scale / 60.0 + 2.0
    sky = wcs.pixel_to_world(moved[:, 0], moved[:, 1]).icrs
    found = cross_match(
        result, sky.ra.deg, sky.dec.deg,
        query_vsx(centre, radius), query_exoplanets(centre, radius),
        max(10.0, 2.5 * scale),
    )
    result.notes.append(f"{found} candidate(s) have a catalog match.")


class VariabilityWorker(BaseWorker):
    """``signals.result`` carries a :class:`~photon.core.variability.SearchResult`."""

    def __init__(
        self,
        stack: np.ndarray,
        alignment: Alignment,
        headers: list,
        saturation: float | None,
        annulus_inner: float,
        annulus_outer: float,
        wcs: object = None,
        wcs_frame: int = 0,
    ) -> None:
        super().__init__()
        self.progress = _Progress()
        self._args = (stack, alignment, headers, saturation, annulus_inner, annulus_outer)
        self._wcs = wcs
        self._wcs_frame = wcs_frame

    def execute(self) -> object:
        stack, alignment = self._args[0], self._args[1]
        result = search_variables(*self._args, progress=self.progress.changed.emit)
        try:
            add_catalog_matches(result, alignment, stack.shape[1:], self._wcs, self._wcs_frame)
        except Exception as exc:  # the measurements are still worth showing
            logger.warning("Catalog cross-match failed: %s", exc)
            result.notes.append("Catalog cross-match failed; see diagnostics.")
        return result
