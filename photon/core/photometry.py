"""Aperture photometry — differential flux measurement across a FITS image stack.

All computations use raw calibrated ADU counts.  Never pass stretched or
display-normalised arrays to functions in this module.

Pipeline:
1. :func:`run_aperture_photometry` — circular aperture + annulus background
   subtraction on every frame, returns flux and magnitude arrays.
2. :func:`build_light_curve` — assembles the differential magnitudes and
   timestamps into an ``astropy.table.Table``.
"""

from __future__ import annotations

import logging
from typing import Optional

import numpy as np
from astropy.stats import SigmaClip
from photutils.aperture import (
    ApertureStats,
    CircularAnnulus,
    CircularAperture,
    aperture_photometry,
)

from photon.core.hot_pixels import hot_pixel_reasons

logger = logging.getLogger(__name__)


class PhotometryError(Exception):
    """Raised when aperture photometry cannot be performed."""


def run_aperture_photometry(
    image_stack: np.ndarray,
    target_xy: tuple[float, float],
    comparison_xys: list[tuple[float, float]],
    aperture_radius: float = 8.0,
    annulus_inner: float = 12.0,
    annulus_outer: float = 20.0,
    *,
    positions: Optional[np.ndarray] = None,
    skip_reasons: Optional[list[str]] = None,
) -> dict:
    """Run differential aperture photometry on a stack of frames.

    For each usable frame the net flux of the target and every comparison is the
    aperture sum minus the sigma-clipped median of the sky annulus times the
    aperture area.  The differential magnitude is the target magnitude minus
    the mean comparison magnitude.

    Parameters
    ----------
    image_stack : np.ndarray
        3-D array of shape ``(N_frames, height, width)`` in calibrated ADU.
    target_xy : tuple[float, float]
        ``(x, y)`` pixel position of the target (0-indexed).
    comparison_xys : list[tuple[float, float]]
        Pixel positions of comparison stars.
    aperture_radius, annulus_inner, annulus_outer : float
        Aperture and sky annulus radii in pixels.
    positions : np.ndarray or None
        ``(N_frames, 1 + N_comp, 2)`` per-frame positions, target first, from
        :func:`photon.core.tracking.track_positions`.  When ``None`` the same
        *target_xy* and *comparison_xys* are used on every frame.
    skip_reasons : list[str] or None
        One entry per frame; a non-empty entry skips that frame.

    Returns
    -------
    dict
        Keys ``target_flux``, ``target_mag``, ``comparison_fluxes``,
        ``differential_mag``, ``snr`` (arrays with ``NaN`` on skipped frames),
        ``scatter`` and ``scatter_all`` (float; without and with the hot-pixel
        frames), ``frame_reasons`` and ``hot_reasons`` (lists of str).  Frames
        with a hot-pixel reason are still measured.

    Raises
    ------
    PhotometryError
        If the stack is not 3-D, there are no comparisons, or no frame at all
        could be measured.
    """
    if image_stack.ndim != 3:
        raise PhotometryError(
            f"image_stack must be 3-D (N, H, W); got shape {image_stack.shape}"
        )
    if not comparison_xys:
        raise PhotometryError("At least one comparison star is required.")

    n_frames, h, w = image_stack.shape
    n_comp = len(comparison_xys)
    if positions is None:
        fixed = np.array([target_xy] + list(comparison_xys), dtype=float)
        positions = np.broadcast_to(fixed, (n_frames,) + fixed.shape)
    reasons = list(skip_reasons) if skip_reasons is not None else [""] * n_frames

    logger.info(
        "Starting photometry: %d frames of %dx%d, %d comparisons, aperture=%.1f",
        n_frames, w, h, n_comp, aperture_radius,
    )

    target_fluxes = np.full(n_frames, np.nan)
    target_mags = np.full(n_frames, np.nan)
    comp_fluxes = np.full((n_frames, n_comp), np.nan)
    clip = SigmaClip(sigma=3.0)

    used = np.zeros((n_frames, 1 + n_comp, 2))
    for i in range(n_frames):
        if reasons[i]:
            continue
        xy = np.asarray(positions[i], dtype=float)
        inside = (
            (xy[:, 0] >= annulus_outer) & (xy[:, 0] <= w - 1 - annulus_outer)
            & (xy[:, 1] >= annulus_outer) & (xy[:, 1] <= h - 1 - annulus_outer)
        )
        if not inside.all():
            bad = xy[~inside][0]
            reasons[i] = (
                f"position ({bad[0]:.1f}, {bad[1]:.1f}) is too close to the image edge "
                f"for an annulus of {annulus_outer:g} px"
            )
            continue

        used[i] = xy
        frame = image_stack[i].astype(float)
        aperture = CircularAperture(xy, r=aperture_radius)
        annulus = CircularAnnulus(xy, r_in=annulus_inner, r_out=annulus_outer)
        total = aperture_photometry(frame, aperture)
        sky = ApertureStats(frame, annulus, sigma_clip=clip).median
        net = np.asarray(total["aperture_sum"], float) - np.asarray(sky, float) * aperture.area

        if not np.all(net > 0):
            reasons[i] = "no flux above the sky for at least one star"
            continue
        target_fluxes[i] = net[0]
        target_mags[i] = -2.5 * np.log10(net[0])
        comp_fluxes[i] = net[1:]

    usable = np.isfinite(target_mags)
    if not usable.any():
        raise PhotometryError(f"No frame could be measured: {reasons[0]}")

    diff_mag = target_mags - np.mean(-2.5 * np.log10(comp_fluxes), axis=1)
    hot = hot_pixel_reasons(
        image_stack, used, np.column_stack([target_fluxes, comp_fluxes]),
        diff_mag, aperture_radius,
    )
    clean = usable & np.array([not r for r in hot])
    scatter_all = float(np.std(diff_mag[usable])) if usable.sum() > 1 else 0.0
    scatter = float(np.std(diff_mag[clean])) if clean.sum() > 1 else 0.0
    if any(hot):
        logger.info("Hot pixels spoil %d of %d frames", sum(map(bool, hot)), n_frames)
    for i, reason in enumerate(reasons):
        if reason:
            logger.info("Frame %d skipped: %s", i, reason)

    return {
        "target_flux": target_fluxes,
        "target_mag": target_mags,
        "comparison_fluxes": comp_fluxes,
        "differential_mag": diff_mag,
        "scatter": scatter,
        "scatter_all": scatter_all,
        "hot_reasons": hot,
        # Poisson-only estimate, in ADU (the gain is not known).
        "snr": np.sqrt(np.clip(target_fluxes, 0, None)),
        "frame_reasons": reasons,
    }


def build_light_curve(
    differential_mags: np.ndarray,
    observation_times: object,
    frame_flags: Optional[np.ndarray] = None,
    frame_reasons: Optional[list[str]] = None,
    hot_reasons: Optional[list[str]] = None,
    unflagged: Optional[set[int]] = None,
) -> object:
    """Assemble photometry results into a light curve Table.

    Parameters
    ----------
    differential_mags : np.ndarray
        Per-frame differential magnitudes, shape ``(N_frames,)``.
    observation_times : astropy.time.Time
        Observation times, one per frame.  If ``None``, an integer frame index
        is stored in the ``time`` column.
    frame_flags : np.ndarray or None
        Boolean mask — ``True`` means the frame is flagged / excluded from
        analysis.  Flagged frames are included in the output but marked
        ``flagged=True``.
    frame_reasons : list[str] or None
        Why a frame was skipped; stored in the ``reason`` column.  Frames with a
        ``NaN`` magnitude are always marked flagged.
    hot_reasons : list[str] or None
        Why hot pixels spoil a frame; such frames start out flagged.
    unflagged : set[int] or None
        Frames the user has chosen to keep despite a hot-pixel reason.

    Returns
    -------
    astropy.table.Table
        Columns: ``time``, ``mag``, ``mag_err``, ``flagged``, ``frame_index``, ``reason``,
        ``hot_pixel``.
    """
    import astropy.time
    from astropy.table import Table

    n = len(differential_mags)
    if frame_flags is None:
        frame_flags = np.zeros(n, dtype=bool)

    hot = list(hot_reasons or [""] * n)
    keep = unflagged or set()
    by_user = np.asarray(frame_flags, dtype=bool)
    auto = np.array([bool(r) and i not in keep for i, r in enumerate(hot)])
    flagged = by_user | auto | ~np.isfinite(differential_mags)
    reasons = [
        skip or hot[i] or ("flagged by you" if by_user[i] else "")
        for i, skip in enumerate(frame_reasons or [""] * n)
    ]
    good = ~flagged
    scatter = float(np.std(differential_mags[good])) if good.sum() > 1 else 0.0
    mag_err = np.full(n, scatter if scatter > 0 else 0.001)

    if observation_times is None:
        times_col = np.arange(n, dtype=float)
    elif isinstance(observation_times, astropy.time.Time):
        times_col = observation_times
    else:
        times_col = np.asarray(observation_times, dtype=float)

    table = Table(
        {
            "time":        times_col,
            "mag":         differential_mags.copy(),
            "mag_err":     mag_err,
            "flagged":     flagged,
            "frame_index": np.arange(n, dtype=int),
            "reason":      np.array(reasons, dtype="U160"),
            "hot_pixel":   np.array(hot, dtype="U160"),
        }
    )
    logger.debug("build_light_curve: %d frames, scatter=%.4f mag", n, scatter)
    return table
