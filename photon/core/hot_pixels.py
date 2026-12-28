"""Find hot pixels and work out which frames they spoil.

Uncalibrated frames keep hot pixels.  They stay put on the sensor while the
stars drift, so one can add light to a star on some frames and not on others.
"""

from __future__ import annotations

import numpy as np

# Flag a frame when hot pixels move its point by more than this share of the
# frame-to-frame noise.
FLAG_FRACTION = 0.5


def hot_pixel_map(stack: np.ndarray, max_frames: int = 60) -> tuple[np.ndarray, np.ndarray]:
    """Positions ``(n, 2)`` (x, y) and excess ADU of the hot pixels of a stack.

    A hot pixel is isolated and bright at a fixed sensor position.  A star core
    is never flagged, even without drift: its neighbours are bright too.
    """
    from scipy.ndimage import maximum_filter, median_filter

    step = max(1, len(stack) // max_frames)
    excess = np.median(
        [frame - median_filter(frame, 5) for frame in stack[::step].astype(float)], axis=0
    )
    sample = stack[len(stack) // 2].astype(float)
    noise = 1.4826 * float(np.median(np.abs(sample - np.median(sample)))) or 1.0
    ring = np.ones((3, 3), dtype=bool)
    ring[1, 1] = False
    neighbour = maximum_filter(excess, footprint=ring, mode="nearest")
    rows, cols = np.nonzero((excess > 10 * noise) & (neighbour < 0.25 * excess))
    return np.column_stack([cols, rows]).astype(float), excess[rows, cols]


def find_hot_pixels(stack: np.ndarray, max_frames: int = 60) -> np.ndarray:
    """``(n, 2)`` x, y of the hot pixels; see :func:`hot_pixel_map`."""
    return hot_pixel_map(stack, max_frames)[0]


def hot_pixel_reasons(
    stack: np.ndarray,
    positions: np.ndarray,
    fluxes: np.ndarray,
    differential_mags: np.ndarray,
    aperture_radius: float,
) -> list[str]:
    """Say, per frame, whether hot pixels spoil the differential magnitude.

    Parameters
    ----------
    stack : np.ndarray
        ``(n_frames, height, width)`` image data.
    positions : np.ndarray
        ``(n_frames, n_stars, 2)`` aperture centres, target first.
    fluxes : np.ndarray
        ``(n_frames, n_stars)`` net fluxes, ``NaN`` on unmeasured frames.
    differential_mags : np.ndarray
        Differential magnitude per frame, ``NaN`` on unmeasured frames.
    aperture_radius : float
        Aperture radius in pixels.

    Notes
    -----
    Each frame is compared with the median frame.  A hot pixel that stays under
    a star on most frames is part of the typical frame, so it is the frames
    without it that are flagged.

    Returns
    -------
    list of str
        ``""`` for a good frame, otherwise why the frame should be left out.
    """
    n_frames, n_stars = fluxes.shape
    reasons = [""] * n_frames
    xy, excess = hot_pixel_map(stack)
    usable = np.isfinite(differential_mags)
    if len(xy) == 0 or usable.sum() < 3:
        return reasons

    added = np.zeros((n_frames, n_stars))
    for i in np.nonzero(usable)[0]:
        for k in range(n_stars):
            distance = np.hypot(xy[:, 0] - positions[i, k, 0], xy[:, 1] - positions[i, k, 1])
            inside = np.clip(aperture_radius + 0.5 - distance, 0.0, 1.0)
            added[i, k] = float(inside @ excess)

    # Magnitude change of each star, then of target minus mean comparison.
    with np.errstate(invalid="ignore"):
        change = 2.5 * np.log10(np.clip(1 - added / fluxes, 1e-3, None))
    weights = np.r_[1.0, np.full(n_stars - 1, -1.0 / (n_stars - 1))]
    parts = change * weights
    parts -= np.nanmedian(parts[usable], axis=0)
    shift = parts.sum(axis=1)

    steps = np.diff(differential_mags[usable])
    noise = 1.4826 * float(np.median(np.abs(steps - np.median(steps)))) / np.sqrt(2)
    limit = FLAG_FRACTION * max(noise, 1e-4)
    for i in np.nonzero(usable & (np.abs(shift) > limit))[0]:
        worst = int(np.argmax(np.abs(parts[i])))
        star = "the target" if worst == 0 else f"comparison {worst}"
        reasons[i] = (
            f"hot pixels move this point by {shift[i] * 1000:+.0f} mmag against a typical "
            f"frame (mostly on {star})"
        )
    return reasons
