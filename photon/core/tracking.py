"""Star tracking — follow stars through a drifting sequence without touching pixels.

For every frame a similarity transform (shift, rotation including meridian
flips, scale) from an *anchor* frame is found by matching star patterns with
``astroalign``.  Aperture positions are carried through those transforms and
then re-centroided in a small box.  Images are never resampled.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np
from scipy.ndimage import maximum_filter

from photon.core.star_detector import detect_stars, estimate_fwhm, snap_to_nearest_star

logger = logging.getLogger(__name__)

# A match is rejected outside these limits.  The frames come from one telescope,
# so the scale between two of them must be very close to 1.
_MAX_SCALE_ERROR = 0.02
_MAX_RMS_PX = 2.0
_MIN_MATCHES = 3
_CONTROL_POINTS = 50


@dataclass
class FrameAlignment:
    """How one frame relates to the anchor frame.

    Attributes
    ----------
    matrix : np.ndarray or None
        3×3 homogeneous transform from anchor to this frame, or ``None``.
    stars : astropy.table.Table or None
        Stars detected in this frame.
    reason : str
        Why the frame could not be matched; empty when it was.
    rms : float
        RMS residual of the matched stars, in pixels.
    """

    matrix: Optional[np.ndarray]
    stars: object = None
    reason: str = ""
    rms: float = 0.0


@dataclass
class Alignment:
    """Transforms for a whole sequence."""

    frames: list[FrameAlignment]
    anchor: int
    fwhm: float

    def transform(
        self, xys: np.ndarray, from_frame: int, to_frame: int
    ) -> Optional[np.ndarray]:
        """Map ``(n, 2)`` pixel positions from one frame to another.

        Returns ``None`` if either frame could not be matched.
        """
        source = self.frames[from_frame].matrix
        dest = self.frames[to_frame].matrix
        points = np.asarray(xys, dtype=float).reshape(-1, 2)
        if from_frame == to_frame:
            return points.copy()
        if source is None or dest is None:
            return None
        matrix = dest @ np.linalg.inv(source)
        return points @ matrix[:2, :2].T + matrix[:2, 2]

    def unmatched(self) -> list[int]:
        """Indices of frames with no transform."""
        return [i for i, f in enumerate(self.frames) if f.matrix is None]


def _positions(stars: object) -> np.ndarray:
    return np.column_stack(
        [np.asarray(stars["x_centroid"], float), np.asarray(stars["y_centroid"], float)]
    )


def _match(source: np.ndarray, target: np.ndarray) -> tuple[np.ndarray, float]:
    """Return ``(3x3 matrix, rms)`` mapping *source* stars onto *target* stars.

    Raises
    ------
    ValueError
        If there are too few stars or the match is not believable.
    """
    import astroalign

    if len(source) < _MIN_MATCHES or len(target) < _MIN_MATCHES:
        raise ValueError(f"too few stars to match ({len(target)} found)")
    try:
        transform, (src, dst) = astroalign.find_transform(
            source[:_CONTROL_POINTS], target[:_CONTROL_POINTS],
            max_control_points=_CONTROL_POINTS,
        )
    except (astroalign.MaxIterError, TypeError, ValueError) as exc:
        raise ValueError(f"star patterns did not match ({exc})") from exc

    rms = float(np.sqrt(np.mean(np.sum((transform(src) - dst) ** 2, axis=1))))
    if abs(float(transform.scale) - 1.0) > _MAX_SCALE_ERROR or rms > _MAX_RMS_PX:
        raise ValueError(
            f"match rejected (scale {float(transform.scale):.3f}, residual {rms:.1f} px)"
        )
    return np.asarray(transform.params, dtype=float), rms


def align_stack(
    stack: np.ndarray,
    fwhm: Optional[float] = None,
    threshold_sigma: float = 5.0,
    progress: Callable[[int, int], None] | None = None,
) -> Alignment:
    """Match every frame of *stack* to the first frame that has enough stars.

    A frame that cannot be matched to the anchor directly is matched to the
    nearest already-matched frame and the two transforms are chained.

    Parameters
    ----------
    stack : np.ndarray
        ``(N, height, width)`` image stack.  It is not modified.
    fwhm : float or None
        Stellar FWHM; ``None`` or ``0`` measures it from the first frame.
    threshold_sigma : float
        Passed to :func:`~photon.core.star_detector.detect_stars`.
    progress : callable or None
        Called as ``progress(done, total)`` after each frame's detection.

    Returns
    -------
    Alignment
        Frames that could not be matched carry a ``reason``.
    """
    n = len(stack)
    if not fwhm:
        fwhm = estimate_fwhm(stack[0])
    stars = []
    for i in range(n):
        stars.append(detect_stars(stack[i], fwhm=fwhm, threshold_sigma=threshold_sigma))
        if progress is not None:
            progress(i + 1, n)

    anchor = next((i for i, s in enumerate(stars) if len(s) >= _MIN_MATCHES), 0)
    frames = [FrameAlignment(None, stars[i]) for i in range(n)]
    frames[anchor].matrix = np.eye(3)

    matched = [anchor]
    for i in range(n):
        if i == anchor:
            continue
        nearest = min(matched, key=lambda j: abs(j - i))
        candidates = [anchor] if nearest == anchor else [anchor, nearest]
        for j in candidates:
            try:
                matrix, rms = _match(_positions(stars[j]), _positions(stars[i]))
            except ValueError as exc:
                frames[i].reason = str(exc)
                continue
            frames[i].matrix = matrix @ frames[j].matrix
            frames[i].rms = rms
            frames[i].reason = ""
            matched.append(i)
            break

    result = Alignment(frames=frames, anchor=anchor, fwhm=fwhm)
    logger.info("Aligned %d of %d frames", n - len(result.unmatched()), n)
    return result


def recentre(
    image: np.ndarray,
    xy: tuple[float, float],
    fwhm: float,
    half_size: int | None = None,
) -> tuple[float, float, bool]:
    """Find the star centre in a small box around *xy*.

    The local maximum nearest *xy* is located, then refined with a
    Gaussian-windowed centroid.

    Parameters
    ----------
    image : np.ndarray
        2-D frame.
    xy : tuple[float, float]
        Predicted or clicked position.
    fwhm : float
        Stellar FWHM in pixels.
    half_size : int or None
        Half-width of the search box; ``max(3, 1.5 * fwhm)`` by default.

    Returns
    -------
    tuple[float, float, bool]
        ``(x, y, found)``.  When no star stands above the noise, *found* is
        ``False`` and the input position is returned unchanged.
    """
    x, y = float(xy[0]), float(xy[1])
    half = half_size or max(3, int(round(1.5 * fwhm)))
    height, width = image.shape

    # Local background and noise from a wider window, robust to nearby stars.
    wide = 3 * half
    xi, yi = int(round(x)), int(round(y))
    if not (0 <= xi < width and 0 <= yi < height):
        return x, y, False
    window = image[max(yi - wide, 0): yi + wide + 1, max(xi - wide, 0): xi + wide + 1]
    background = float(np.median(window))
    noise = 1.4826 * float(np.median(np.abs(window - background))) or 1.0

    y0, x0 = max(yi - half, 0), max(xi - half, 0)
    box = image[y0: yi + half + 1, x0: xi + half + 1] - background
    # Of the peaks standing clear of the noise, take the one nearest the given
    # position, so that a brighter neighbour cannot capture the aperture.
    is_peak = (box == maximum_filter(box, size=3, mode="nearest")) & (box >= 5.0 * noise)
    rows, cols = np.nonzero(is_peak)
    if rows.size == 0:
        return x, y, False
    nearest = int(np.argmin(np.hypot(x0 + cols - x, y0 + rows - y)))
    cx, cy = float(x0 + cols[nearest]), float(y0 + rows[nearest])

    x_new, y_new = _windowed_centroid(image, background, cx, cy, fwhm)
    # A window that wanders far from its peak has latched onto something else.
    if np.hypot(x_new - cx, y_new - cy) > max(1.5, 0.5 * fwhm):
        return cx, cy, True
    return x_new, y_new, True


def _windowed_centroid(
    image: np.ndarray, background: float, x: float, y: float, fwhm: float
) -> tuple[float, float]:
    """Iterative Gaussian-windowed centroid (as SExtractor's ``XWIN``).

    The window suppresses neighbouring stars that a plain centroid would blend in.
    """
    sigma = max(fwhm, 2.0) / 2.355
    reach = max(3, int(np.ceil(3 * sigma)))
    height, width = image.shape
    for _ in range(10):
        x0, y0 = max(int(round(x)) - reach, 0), max(int(round(y)) - reach, 0)
        x1 = min(int(round(x)) + reach + 1, width)
        y1 = min(int(round(y)) + reach + 1, height)
        rows, cols = np.mgrid[y0:y1, x0:x1]
        flux = np.clip(image[y0:y1, x0:x1] - background, 0, None)
        weights = flux * np.exp(-((cols - x) ** 2 + (rows - y) ** 2) / (2 * sigma**2))
        total = float(weights.sum())
        if total <= 0:
            break
        dx = 2.0 * float((weights * (cols - x)).sum()) / total
        dy = 2.0 * float((weights * (rows - y)).sum()) / total
        x, y = x + dx, y + dy
        if abs(dx) + abs(dy) < 0.01:
            break
    return float(x), float(y)


def track_positions(
    stack: np.ndarray,
    alignment: Alignment,
    positions: list[tuple[float, float]],
    reference_frame: int = 0,
    margin: float = 20.0,
    labels: list[str] | None = None,
) -> tuple[np.ndarray, list[str]]:
    """Follow *positions*, given on *reference_frame*, through the whole stack.

    Parameters
    ----------
    stack : np.ndarray
        ``(N, height, width)`` image stack.
    alignment : Alignment
        Result of :func:`align_stack` for the same stack.
    positions : list of (x, y)
        Star positions on the reference frame.
    reference_frame : int
        Frame on which *positions* were chosen.
    margin : float
        Distance every position must keep from the image edge, normally the
        outer annulus radius.
    labels : list of str or None
        Names used in skip reasons; ``target``, ``comparison 1``… by default.

    Returns
    -------
    xy : np.ndarray
        ``(N, n_stars, 2)`` positions, ``NaN`` for skipped frames.
    reasons : list of str
        One entry per frame: empty if usable, otherwise why it was skipped.

    Raises
    ------
    ValueError
        If the reference frame itself could not be matched.
    """
    if alignment.frames[reference_frame].matrix is None:
        raise ValueError(
            f"Frame {reference_frame} could not be matched; choose stars on another frame."
        )
    n, height, width = stack.shape
    if labels is None:
        labels = ["target"] + [f"comparison {i}" for i in range(1, len(positions))]

    xy = np.full((n, len(positions), 2), np.nan)
    reasons = [""] * n
    max_shift = max(2.0, 1.5 * alignment.fwhm)

    for i in range(n):
        predicted = alignment.transform(positions, reference_frame, i)
        if predicted is None:
            reasons[i] = f"not matched: {alignment.frames[i].reason}"
            continue

        def outside(points: np.ndarray) -> list[str]:
            return [
                labels[k]
                for k, (x, y) in enumerate(points)
                if not (margin <= x <= width - 1 - margin and margin <= y <= height - 1 - margin)
            ]

        if gone := outside(predicted):
            reasons[i] = f"aperture leaves the image ({', '.join(gone)})"
            continue

        current = predicted.copy()
        for k, (px, py) in enumerate(predicted):
            cx, cy, found = recentre(stack[i], (px, py), alignment.fwhm)
            if not found:
                reasons[i] = f"{labels[k]} not visible at its expected position"
                break
            if np.hypot(cx - px, cy - py) <= max_shift:
                current[k] = cx, cy
        if reasons[i]:
            continue

        if gone := outside(current):
            reasons[i] = f"aperture leaves the image ({', '.join(gone)})"
            continue
        xy[i] = current

    return xy, reasons


def locate_star(
    image: np.ndarray,
    click_xy: tuple[float, float],
    fwhm: float,
    stars: object = None,
) -> Optional[tuple[float, float]]:
    """Turn a clicked position into a star position.

    The image is centroided at the click first.  Only if that finds nothing is
    a detected star within one FWHM of the click used.

    Returns
    -------
    tuple[float, float] or None
        ``None`` when there is no star at the clicked position.
    """
    x, y, found = recentre(image, click_xy, fwhm)
    if found:
        return x, y
    row = snap_to_nearest_star(*click_xy, stars, max_distance_px=fwhm)
    if row is None:
        return None
    return float(stars["x_centroid"][row]), float(stars["y_centroid"][row])


def saturation_level(stack: np.ndarray, headers: list | None = None) -> Optional[float]:
    """Return the pixel value at which the camera saturates.

    ``SATURATE`` from the first header is used when present.  Otherwise the
    smallest of the 12-, 14- and 16-bit ceilings that no pixel exceeds is
    assumed, or ``None`` for data beyond 16 bits.
    """
    if headers:
        value = headers[0].get("SATURATE")
        if value is not None:
            return float(value)
    peak = float(np.nanmax(stack))
    return next((float(c) for c in (4095, 16383, 65535) if peak <= c), None)


def screen_comparisons(
    stack: np.ndarray,
    alignment: Alignment,
    positions: list[tuple[float, float]],
    reference_frame: int = 0,
    margin: float = 20.0,
    saturation: Optional[float] = None,
    max_stars: int | None = None,
) -> tuple[list[tuple[float, float]], list[str]]:
    """Check that stars are usable as comparisons on *every* matched frame.

    A star is rejected if its aperture ever leaves the image, if it cannot be
    found on any frame, or if its peak ever reaches 90 % of *saturation*.

    Returns
    -------
    accepted : list of (x, y)
        Positions that passed, at most *max_stars*, in the order given.
    rejections : list of str
        For each position in *positions* that was examined, why it was rejected
        (empty string if accepted).
    """
    _, height, width = stack.shape
    limit = None if saturation is None else 0.9 * saturation
    accepted: list[tuple[float, float]] = []
    rejections: list[str] = []
    for position in positions:
        if max_stars is not None and len(accepted) >= max_stars:
            break
        reason = ""
        for i in range(len(stack)):
            moved = alignment.transform([position], reference_frame, i)
            if moved is None:
                continue
            x, y = moved[0]
            if not (margin <= x <= width - 1 - margin and margin <= y <= height - 1 - margin):
                reason = f"leaves the image on frame {i}"
                break
            cx, cy, found = recentre(stack[i], (x, y), alignment.fwhm)
            if not found:
                reason = f"not visible on frame {i}"
                break
            xi, yi = int(round(cx)), int(round(cy))
            if limit is not None and stack[i][yi - 2: yi + 3, xi - 2: xi + 3].max() >= limit:
                reason = f"saturated on frame {i}"
                break
        rejections.append(reason)
        if not reason:
            accepted.append((float(position[0]), float(position[1])))
    return accepted, rejections


def count_saturated_frames(
    stack: np.ndarray,
    alignment: Alignment,
    position: tuple[float, float],
    reference_frame: int,
    saturation: Optional[float],
) -> int:
    """Number of matched frames on which the star reaches 90 % of *saturation*."""
    if saturation is None:
        return 0
    count = 0
    for i in range(len(stack)):
        moved = alignment.transform([position], reference_frame, i)
        if moved is None:
            continue
        xi, yi = np.rint(moved[0]).astype(int)
        box = stack[i][max(yi - 2, 0): yi + 3, max(xi - 2, 0): xi + 3]
        count += bool(box.size and box.max() >= 0.9 * saturation)
    return count
