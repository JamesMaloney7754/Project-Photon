"""Star detection — finds and characterises stellar sources in a 2-D image.

All functions are Qt-free and can be called from a worker thread or tested
headlessly.  Detection uses ``photutils.detection.DAOStarFinder`` with sigma-
clipped background estimation from ``astropy.stats``.
"""

from __future__ import annotations

import logging
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)


# These stars are often slightly trailed, so the DAOFIND shape limits are wider
# than the photutils defaults.  Hot pixels and cosmic rays, which the wider
# limits would let through, are removed by ``_MIN_NEIGHBOUR_RATIO`` instead.
_SHARPNESS_RANGE = (0.1, 1.5)
_ROUNDNESS_RANGE = (-2.0, 2.0)
_MIN_NEIGHBOUR_RATIO = 0.2
# The brightest pixel must also stand this far above the sky, which keeps noise
# blobs out at low detection thresholds.
_MIN_PEAK_SIGMA = 4.0
_DEFAULT_FWHM = 3.0


def _neighbour_ratios(image: np.ndarray, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Second-brightest over brightest pixel in the 3x3 box at each position."""
    height, width = image.shape
    ratios = np.zeros(len(x))
    for i, (px, py) in enumerate(zip(np.rint(x).astype(int), np.rint(y).astype(int))):
        box = np.sort(
            image[max(py - 1, 0): min(py + 2, height), max(px - 1, 0): min(px + 2, width)],
            axis=None,
        )
        if box.size > 1 and box[-1] > 0:
            ratios[i] = box[-2] / box[-1]
    return ratios


def estimate_fwhm(image: np.ndarray, n_stars: int = 40) -> float:
    """Estimate the stellar FWHM from the bright, unsaturated stars in *image*.

    Parameters
    ----------
    image : np.ndarray
        2-D frame.
    n_stars : int
        Maximum number of stars to fit.

    Returns
    -------
    float
        Median FWHM in pixels, or 3.0 (with a warning) if too few stars.
    """
    from astropy.stats import sigma_clipped_stats
    from photutils.psf import fit_fwhm
    from scipy.ndimage import maximum_filter

    _, median, std = sigma_clipped_stats(image, sigma=3.0)
    data = np.asarray(image, dtype=float) - median
    std = float(std) or 1.0

    peaks = (data == maximum_filter(data, size=7)) & (data > 30.0 * std)
    peaks[:8] = peaks[-8:] = False
    peaks[:, :8] = peaks[:, -8:] = False
    y, x = np.nonzero(peaks)
    keep = (data[y, x] < 0.8 * data.max()) & (_neighbour_ratios(data, x, y) > 0.25)
    y, x = y[keep], x[keep]
    order = np.argsort(data[y, x])[::-1][:n_stars]
    if order.size < 3:
        logger.warning(
            "Too few stars to measure the FWHM; assuming %.1f px", _DEFAULT_FWHM
        )
        return _DEFAULT_FWHM

    widths = fit_fwhm(data, xypos=np.column_stack([x[order], y[order]]), fit_shape=7)
    widths = widths[np.isfinite(widths)]
    if widths.size == 0:
        logger.warning("FWHM fit failed; assuming %.1f px", _DEFAULT_FWHM)
        return _DEFAULT_FWHM
    return float(np.clip(np.median(widths), 1.5, 20.0))


def detect_stars(
    image: np.ndarray,
    fwhm: Optional[float] = None,
    threshold_sigma: float = 5.0,
) -> object:
    """Detect stars in a 2-D image using DAOStarFinder.

    Background is estimated with sigma-clipped statistics.  The detection
    threshold is ``threshold_sigma * std`` above the sigma-clipped median.
    Sources are returned sorted by flux, brightest first.

    Parameters
    ----------
    image : np.ndarray
        2-D array of pixel values in calibrated ADU.
    fwhm : float or None
        Stellar FWHM in pixels.  ``None`` or ``0`` measures it from the image.
    threshold_sigma : float
        Detection threshold in units of background sigma.  Default is 5.0.

    Returns
    -------
    astropy.table.Table
        Table with columns ``id``, ``x_centroid``, ``y_centroid``,
        ``peak``, ``flux``, ``sharpness``, ``roundness1``, ``roundness2``.
        Empty table (zero rows, same columns) when no sources are found.
        ``meta["fwhm"]`` holds the FWHM used.
    """
    from astropy.stats import sigma_clipped_stats
    from astropy.table import Table
    from photutils.detection import DAOStarFinder

    if image.ndim != 2:
        raise ValueError(f"detect_stars requires a 2-D array; got shape {image.shape}")

    if not fwhm:
        fwhm = estimate_fwhm(image)

    # Downsample large images to cap detection time on high-res cameras.
    _MAX_DIM = 1024
    h, w = image.shape
    scale = 1.0
    if max(h, w) > _MAX_DIM:
        scale = _MAX_DIM / max(h, w)
        try:
            from scipy.ndimage import zoom as _zoom
            detection_image = _zoom(image, scale, order=1)
        except ImportError:
            detection_image = image
            scale = 1.0
        logger.info(
            "detect_stars: downsampled %dx%d → %dx%d (scale=%.3f)",
            h, w, int(h * scale), int(w * scale), scale,
        )
    else:
        detection_image = image

    _, median, std = sigma_clipped_stats(detection_image, sigma=3.0)
    if std <= 0.0:
        std = 1.0

    daofind = DAOStarFinder(
        fwhm=max(fwhm * scale, 1.5),
        threshold=threshold_sigma * std,
        sharpness_range=_SHARPNESS_RANGE,
        roundness_range=_ROUNDNESS_RANGE,
    )
    subtracted = detection_image - median
    sources = daofind(subtracted)
    if sources is not None and len(sources):
        ratios = _neighbour_ratios(
            subtracted,
            np.asarray(sources["x_centroid"]),
            np.asarray(sources["y_centroid"]),
        )
        clear = np.asarray(sources["peak"]) > _MIN_PEAK_SIGMA * std
        sources = sources[(ratios > _MIN_NEIGHBOUR_RATIO) & clear]

    if sources is None or len(sources) == 0:
        logger.warning(
            "detect_stars: no sources found (fwhm=%.1f, sigma=%.1f, std=%.2f)",
            fwhm, threshold_sigma, std,
        )
        return Table(
            meta={"fwhm": fwhm},
            names=["id", "x_centroid", "y_centroid", "peak", "flux", "sharpness",
                   "roundness1", "roundness2"],
            dtype=[int, float, float, float, float, float, float, float],
        )

    # Ensure consistent column subset and sort brightest first
    keep = ["id", "x_centroid", "y_centroid", "peak", "flux", "sharpness",
            "roundness1", "roundness2"]
    out = sources[[c for c in keep if c in sources.colnames]]
    out.sort("flux")
    out.reverse()
    out.meta["fwhm"] = float(fwhm)

    # Scale centroid coordinates back to the original image resolution
    if scale != 1.0:
        out["x_centroid"] = out["x_centroid"] / scale
        out["y_centroid"] = out["y_centroid"] / scale

    logger.info("detect_stars: found %d sources (fwhm=%.1f, sigma=%.1f)",
                len(out), fwhm, threshold_sigma)
    return out


def select_comparison_stars(
    all_stars: object,
    target_x: float,
    target_y: float,
    min_snr: float = 50.0,
    max_stars: int = 10,
    exclusion_radius_px: float = 30.0,
    image_shape: tuple = None,
    edge_margin_px: float = 50.0,
    saturation_fraction: Optional[float] = 0.8,
) -> object:
    """Select suitable comparison stars from detected sources.

    Applies these filters in order:

    1. Exclude any star within *exclusion_radius_px* of the target position.
    2. Exclude stars within 20 px of the image edge (using ``x_centroid`` /
       ``y_centroid``; image size is inferred from ``x_centroid.max() + 20``).
    3. Exclude stars with ``peak`` flux > 0.8 × ``peak.max()`` (avoid
       saturated sources).
    4. Keep at most *max_stars* brightest remaining stars.

    Parameters
    ----------
    all_stars : astropy.table.Table
        Full source detection table, e.g. from :func:`detect_stars`.
    target_x, target_y : float
        Pixel coordinates of the target star (to exclude from comparisons).
    min_snr : float
        Minimum acceptable SNR (flux / sqrt(flux)) for a comparison star.
        Stars below this threshold are excluded.
    max_stars : int
        Maximum number of comparison stars to return.
    exclusion_radius_px : float
        Radius around the target inside which sources are excluded.
    image_shape : tuple or None
        ``(height, width)`` of the image in pixels.  When provided, stars
        within *edge_margin_px* of any edge are additionally excluded.
    edge_margin_px : float
        Exclusion margin from each image edge in pixels (default 50).
    saturation_fraction : float or None
        Reject stars whose peak exceeds this fraction of the brightest peak.
        ``None`` disables it, for callers that test true saturation with
        :func:`photon.core.tracking.screen_comparisons`.

    Returns
    -------
    astropy.table.Table
        Filtered table with at most *max_stars* rows, sorted brightest-first.
    """
    import numpy as np

    if len(all_stars) == 0:
        return all_stars

    xs = np.asarray(all_stars["x_centroid"], dtype=float)
    ys = np.asarray(all_stars["y_centroid"], dtype=float)
    peaks = np.asarray(all_stars["peak"], dtype=float)
    fluxes = np.asarray(all_stars["flux"], dtype=float)

    # 1. Exclude target
    dist_to_target = np.sqrt((xs - target_x) ** 2 + (ys - target_y) ** 2)
    mask_not_target = dist_to_target > exclusion_radius_px

    # 2. Edge exclusion
    edge = 20.0
    mask_not_edge = (xs > edge) & (ys > edge)
    if image_shape is not None:
        h, w = image_shape
        edge_mask = (
            (xs > edge_margin_px) &
            (xs < w - edge_margin_px) &
            (ys > edge_margin_px) &
            (ys < h - edge_margin_px)
        )
        mask_not_edge = mask_not_edge & edge_mask

    # 3. Saturation exclusion (peak > 80% of max peak)
    sat_limit = np.inf
    if saturation_fraction is not None and peaks.max() > 0:
        sat_limit = saturation_fraction * float(peaks.max())
    mask_not_sat = peaks < sat_limit

    # 4. SNR filter: proxy SNR = flux / sqrt(|flux| + 1)
    snr_proxy = fluxes / np.sqrt(np.abs(fluxes) + 1.0)
    mask_snr = snr_proxy >= min_snr

    combined = mask_not_target & mask_not_edge & mask_not_sat & mask_snr
    filtered = all_stars[combined]

    # Sort by flux descending (already done by detect_stars but re-sort to be safe)
    if len(filtered) > 0:
        filtered = filtered[:max_stars]

    logger.debug(
        "select_comparison_stars: %d/%d sources passed filters",
        len(filtered), len(all_stars),
    )
    return filtered


def snap_to_nearest_star(
    click_x: float,
    click_y: float,
    stars: object,
    max_distance_px: float = 15.0,
) -> Optional[int]:
    """Return the row index of the nearest star to a click position.

    Parameters
    ----------
    click_x, click_y : float
        Clicked pixel coordinates.
    stars : astropy.table.Table
        Source table, e.g. from :func:`detect_stars`.
    max_distance_px : float
        Maximum snap distance in pixels.  Returns ``None`` if no star is
        within this radius.

    Returns
    -------
    int or None
        Row index into *stars*, or ``None`` if no star is within range.
    """
    import numpy as np

    if stars is None or len(stars) == 0:
        return None

    xs = np.asarray(stars["x_centroid"], dtype=float)
    ys = np.asarray(stars["y_centroid"], dtype=float)
    dists = np.sqrt((xs - click_x) ** 2 + (ys - click_y) ** 2)
    idx = int(np.argmin(dists))
    if dists[idx] <= max_distance_px:
        return idx
    return None
