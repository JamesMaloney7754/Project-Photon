"""Search every usable star for transit-like dips and general variability.

The results are **candidates**, never detections.

Method
------
1. Measure all stars detected on the alignment's anchor frame.  A star is
   *usable* if its aperture stays in the image on every matched frame, it never
   saturates, and its median signal-to-noise is at least ``MIN_SNR``.
2. Correct each star with a weighted ensemble of stable stars that leaves the
   star itself out.  Isolated single-frame outliers are dropped.
3. *Trends*: regress each light curve on the field's x and y drift, the sky
   level and the airmass.
4. *Variability*: the scatter left after the trends, divided by the scatter
   typical of stars of the same brightness.
5. *Dips*: fit a box-shaped dimming **together with** the trend terms, so a dip
   that only follows a trend earns nothing.

Score
-----
``transit`` and ``variability`` are each expressed as robust standard
deviations above the typical star of this field.  Then::

    score = max(transit, variability) * blend_factor * trend_factor
    blend_factor = 1 / (1 + neighbour_flux / star_flux)
    trend_factor = 1 - trend_r2 / 2

where ``trend_r2`` is the fraction of the light curve's variance that drift,
sky and airmass explain.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

from photon.core.tracking import Alignment, recentre

logger = logging.getLogger(__name__)

MIN_SNR = 20.0
_MIN_FRAMES = 20
_MIN_IN_DIP = 8
_DURATIONS_H = (0.75, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0)
_CENTRE_STEP_H = 0.1
_ENSEMBLE_SIZE = 150
_OUTLIER_SIGMA = 5.0
_MAX_AFFECTED = 0.4   # drop a star with hot pixels on more of its frames than this


class VariabilityError(Exception):
    """Raised when the sequence cannot be searched at all."""


@dataclass
class Candidate:
    """One measured star.  ``x``/``y`` are pixels on the anchor frame."""

    x: float
    y: float
    magnitude: float          # instrumental
    snr: float
    curve: np.ndarray         # differential magnitude per frame, NaN if unused
    scatter: float            # after removing trends, mag
    excess: float             # scatter / typical scatter at this brightness
    variability: float        # robust sigmas above the typical star
    transit: float            # robust sigmas above the typical star
    depth: float              # best dip, mag
    duration_h: float
    centre_h: float           # hours after the first frame
    blend: float              # neighbour flux / star flux
    trend_r2: float
    box_fraction: float = 0.0  # share of the leftover variance a box explains
    score: float = 0.0
    match: str = ""

    @property
    def kind(self) -> str:
        dip = self.depth > 0 and (self.box_fraction > 0.5 or self.transit >= self.variability)
        return "dip" if dip else "variable"


@dataclass
class SearchResult:
    """All usable stars, highest score first."""

    candidates: list[Candidate]
    anchor: int
    hours: np.ndarray                      # per frame; NaN if unknown
    n_detected: int
    notes: list[str] = field(default_factory=list)

    def rank_near(self, x: float, y: float, radius: float = 3.0) -> Optional[int]:
        """1-based rank of the star within *radius* px of ``(x, y)``, or ``None``."""
        for rank, c in enumerate(self.candidates, start=1):
            if np.hypot(c.x - x, c.y - y) <= radius:
                return rank
        return None


# ── Sensor defects ──────────────────────────────────────────────────────────


def find_hot_pixels(stack: np.ndarray, max_frames: int = 60) -> np.ndarray:
    """``(n, 2)`` x, y of isolated pixels that are bright at a fixed sensor position.

    Uncalibrated frames keep hot pixels, and a star drifting over one looks as
    if it brightened.  A star core is never flagged, even without drift: its
    neighbours are bright too.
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
    return np.column_stack([cols, rows]).astype(float)


# ── Measurement ─────────────────────────────────────────────────────────────


def _offsets(inner: float, outer: float) -> tuple[np.ndarray, np.ndarray]:
    reach = int(np.ceil(outer))
    dy, dx = np.mgrid[-reach: reach + 1, -reach: reach + 1]
    distance = np.hypot(dx, dy)
    keep = (distance >= inner) & (distance <= outer)
    return dx[keep], dy[keep]


def measure_stars(
    stack: np.ndarray,
    alignment: Alignment,
    saturation: Optional[float],
    aperture_radius: float,
    annulus_inner: float,
    annulus_outer: float,
    progress: Callable[[int, int], None] | None = None,
) -> dict:
    """Aperture photometry of every in-frame star on every matched frame.

    Returns
    -------
    dict
        ``xy`` (n_stars, 2) on the anchor frame; ``flux`` and ``noise``
        (n_frames, n_stars); ``drift`` (n_frames, 2); ``sky`` (n_frames);
        ``blend`` (n_stars); ``frames`` (matched indices); ``n_detected``;
        ``affected`` (n_frames, n_stars), true where a hot pixel was in the
        aperture; ``n_hot``.
    """
    from photutils.aperture import CircularAperture, aperture_photometry

    n_frames, height, width = stack.shape
    stars = alignment.frames[alignment.anchor].stars
    if stars is None or len(stars) == 0:
        raise VariabilityError("No stars were detected on the reference frame.")
    all_xy = np.column_stack([stars["x_centroid"], stars["y_centroid"]]).astype(float)
    detect_flux = np.asarray(stars["flux"], dtype=float)
    frames = [i for i in range(n_frames) if alignment.frames[i].matrix is not None]

    inside = np.ones(len(all_xy), dtype=bool)
    positions = {}
    margin = annulus_outer + 2
    for i in frames:
        xy = alignment.transform(all_xy, alignment.anchor, i)
        positions[i] = xy
        inside &= (
            (xy[:, 0] >= margin) & (xy[:, 0] <= width - 1 - margin)
            & (xy[:, 1] >= margin) & (xy[:, 1] <= height - 1 - margin)
        )
    keep = np.nonzero(inside)[0]
    if keep.size < 5:
        raise VariabilityError("Fewer than five stars stay in the image on every frame.")

    fwhm = alignment.fwhm
    xy0 = all_xy[keep]
    blend = np.zeros(keep.size)
    for n, (x, y) in enumerate(xy0):
        distance = np.hypot(all_xy[:, 0] - x, all_xy[:, 1] - y)
        near = (distance > 0.5) & (distance < aperture_radius + fwhm)
        blend[n] = detect_flux[near].sum() / max(detect_flux[keep[n]], 1e-9)

    dx, dy = _offsets(annulus_inner, annulus_outer)
    core_y, core_x = (a.ravel() for a in np.mgrid[-2:3, -2:3])
    guides = np.argsort(detect_flux[keep])[::-1][:60]

    hot = find_hot_pixels(stack)
    shape = (len(frames), keep.size)
    affected = np.zeros(shape, dtype=bool)
    flux, noise = np.zeros(shape), np.zeros(shape)
    saturated = np.zeros(keep.size, dtype=bool)
    drift = np.zeros((len(frames), 2))
    sky_level = np.zeros(len(frames))

    for t, i in enumerate(frames):
        image = stack[i].astype(float)
        xy = positions[i][keep]
        # Refine the pattern match by the typical offset of the bright stars.
        shifts = []
        for k in guides:
            x, y, found = recentre(image, tuple(xy[k]), fwhm)
            if found and np.hypot(x - xy[k, 0], y - xy[k, 1]) < 1.5:
                shifts.append((x - xy[k, 0], y - xy[k, 1]))
        if shifts:
            xy = xy + np.median(shifts, axis=0)

        if len(hot):
            distance = np.hypot(xy[:, None, 0] - hot[:, 0], xy[:, None, 1] - hot[:, 1])
            affected[t] = distance.min(axis=1) <= aperture_radius + 1.0

        cols = np.rint(xy[:, 0]).astype(int)
        rows = np.rint(xy[:, 1]).astype(int)
        ring = image[rows[:, None] + dy, cols[:, None] + dx]
        median = np.median(ring, axis=1)
        std = ring.std(axis=1)
        clipped = np.where(np.abs(ring - median[:, None]) <= 3 * std[:, None], ring, np.nan)
        sky = np.nanmedian(clipped, axis=1)
        sky_std = np.nanstd(clipped, axis=1)

        aperture = CircularAperture(xy, r=aperture_radius)
        total = np.asarray(aperture_photometry(image, aperture)["aperture_sum"], float)
        flux[t] = total - sky * aperture.area
        noise[t] = sky_std * np.sqrt(aperture.area * (1 + aperture.area / dx.size))
        if saturation is not None:
            peak = image[rows[:, None] + core_y, cols[:, None] + core_x].max(axis=1)
            saturated |= peak >= 0.9 * saturation

        drift[t] = positions[i][keep].mean(axis=0) - xy0.mean(axis=0)
        sky_level[t] = float(np.median(sky))
        if progress is not None:
            progress(t + 1, len(frames))

    snr = np.median(flux / np.maximum(noise, 1e-9), axis=0)
    usable = (
        ~saturated & (snr >= MIN_SNR) & np.all(flux > 0, axis=0)
        & (affected.mean(axis=0) <= _MAX_AFFECTED)
    )
    if usable.sum() < 5:
        raise VariabilityError("Fewer than five stars are bright enough and unsaturated.")

    return {
        "xy": xy0[usable],
        "flux": flux[:, usable],
        "snr": snr[usable],
        "drift": drift,
        "sky": sky_level,
        "blend": blend[usable],
        "frames": np.array(frames),
        "n_detected": len(all_xy),
        "affected": affected[:, usable],
        "n_hot": len(hot),
    }


# ── Analysis ────────────────────────────────────────────────────────────────


def _robust_sigma(values: np.ndarray, axis: int | None = None) -> np.ndarray:
    median = np.nanmedian(values, axis=axis, keepdims=True)
    return 1.4826 * np.nanmedian(np.abs(values - median), axis=axis)


def _sigmas_above_typical(values: np.ndarray) -> np.ndarray:
    spread = float(_robust_sigma(values)) or 1.0
    return (values - np.median(values)) / spread


def ensemble_correct(flux: np.ndarray, snr: np.ndarray) -> np.ndarray:
    """Differential magnitudes against a leave-one-out ensemble of stable stars.

    Parameters
    ----------
    flux : np.ndarray
        ``(n_frames, n_stars)`` net fluxes, positive, or ``NaN`` where unusable.
    snr : np.ndarray
        Median signal-to-noise per star, used to choose the first ensemble.
    """
    magnitudes = -2.5 * np.log10(flux)
    relative = magnitudes - np.nanmedian(magnitudes, axis=0)
    present = np.isfinite(relative)
    filled = np.where(present, relative, 0.0)
    members = np.argsort(snr)[::-1][:_ENSEMBLE_SIZE]
    weights = np.zeros(flux.shape[1])
    weights[members] = snr[members] ** 2 / np.mean(snr[members] ** 2)

    curves = relative
    for _ in range(3):
        # Remove each star's own contribution from the sum it is compared with.
        weighted = (filled @ weights)[:, None] - filled * weights
        total = (present @ weights)[:, None] - present * weights
        curves = relative - weighted / total
        curves = curves - np.nanmedian(curves, axis=0)
        sigma = np.maximum(_robust_sigma(curves, axis=0), 1e-4)
        stable = members[sigma[members] <= np.percentile(sigma[members], 70)]
        if stable.size < 3:
            break
        weights = np.zeros_like(weights)
        weights[stable] = 1.0 / sigma[stable] ** 2
    return curves


def _drop_single_outliers(curves: np.ndarray) -> np.ndarray:
    """Replace isolated jumps (cosmic rays, satellites) with the local median.

    A real dip spans many frames, so it survives.
    """
    from scipy.ndimage import median_filter

    smooth = median_filter(curves, size=(5, 1), mode="nearest")
    residual = curves - smooth
    limit = _OUTLIER_SIGMA * np.maximum(_robust_sigma(residual, axis=0), 1e-4)
    return np.where(np.abs(residual) > limit, smooth, curves)


def _typical_scatter(magnitude: np.ndarray, scatter: np.ndarray) -> np.ndarray:
    """Median scatter of the stars closest in brightness to each star."""
    order = np.argsort(magnitude)
    half = max(10, min(40, len(order) // 4))
    typical = np.empty_like(scatter)
    for rank, star in enumerate(order):
        low = max(0, min(rank - half, len(order) - 2 * half))
        typical[star] = np.median(scatter[order[low: low + 2 * half + 1]])
    return np.maximum(typical, 1e-4)


def _box_search(
    residual: np.ndarray, basis: np.ndarray, hours: np.ndarray, noise: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Best dimming box per star, fitted jointly with the trend *basis*.

    Returns ``(snr, depth, duration_h, centre_h, fraction)``, one value per
    star, where *fraction* is the share of the residual variance the box explains.
    """
    n_stars = residual.shape[1]
    best = [np.zeros(n_stars) for _ in range(5)]
    span = hours.max() - hours.min()
    centres = np.arange(hours.min(), hours.max() + _CENTRE_STEP_H, _CENTRE_STEP_H)
    for duration in _DURATIONS_H:
        if duration > 0.7 * span:
            continue
        boxes = (np.abs(hours[None, :] - centres[:, None]) < duration / 2).astype(float)
        count = boxes.sum(axis=1)
        valid = (count >= _MIN_IN_DIP) & (len(hours) - count >= _MIN_FRAMES)
        if not valid.any():
            continue
        boxes, at = boxes[valid], centres[valid]
        boxes = boxes - (boxes @ basis) @ basis.T  # the part trends cannot explain
        norm = np.einsum("ij,ij->i", boxes, boxes)
        keep = norm > 1.0
        if not keep.any():
            continue
        boxes, at, norm = boxes[keep], at[keep], norm[keep]
        depth = (boxes @ residual) / norm[:, None]
        # Scatter left after the box, so a star with other structure scores lower.
        left = np.maximum(
            (residual**2).sum(axis=0)[None, :] - depth**2 * norm[:, None], 0
        ) / len(hours)
        sigma = np.maximum(np.sqrt(left), noise[None, :])
        snr = depth * np.sqrt(norm)[:, None] / sigma
        index = np.argmax(snr, axis=0)
        columns = np.arange(n_stars)
        better = snr[index, columns] > best[0]
        explained = depth[index, columns] ** 2 * norm[index]
        fraction = explained / np.maximum((residual**2).sum(axis=0), 1e-12)
        for target, value in zip(
            best,
            (
                snr[index, columns], depth[index, columns], np.full(n_stars, duration),
                at[index], fraction,
            ),
        ):
            target[better] = value[better]
    return tuple(best)


def analyse(
    measured: dict,
    hours: Optional[np.ndarray],
    airmass: Optional[np.ndarray],
    n_frames: int,
    anchor: int,
) -> SearchResult:
    """Score the stars in *measured* (from :func:`measure_stars`).

    Parameters
    ----------
    hours : np.ndarray or None
        Time of every frame in hours after the first; ``None`` if unknown, in
        which case no dip search is made.
    airmass : np.ndarray or None
        Airmass of every frame, if known.
    """
    frames = measured["frames"]
    if len(frames) < _MIN_FRAMES:
        raise VariabilityError(
            f"At least {_MIN_FRAMES} matched frames are needed; there are {len(frames)}."
        )
    notes: list[str] = []
    affected = measured["affected"]
    flux = np.where(affected, np.nan, measured["flux"])
    curves = ensemble_correct(flux, measured["snr"])
    # Frames spoiled by a hot pixel take the neighbouring level while fitting,
    # and are blanked again in the output.
    for k in np.nonzero(affected.any(axis=0))[0]:
        good = ~affected[:, k]
        curves[:, k] = np.interp(np.arange(len(frames)), np.nonzero(good)[0], curves[good, k])
    curves = _drop_single_outliers(curves)
    if measured["n_hot"]:
        notes.append(
            f"{measured['n_hot']} hot pixels found; frames where one fell on a star are left out."
        )

    terms = [measured["drift"][:, 0], measured["drift"][:, 1], measured["sky"]]
    if airmass is not None and np.all(np.isfinite(airmass[frames])):
        terms.append(airmass[frames])
    else:
        notes.append("Airmass is not recorded, so airmass trends are not removed.")
    columns = [np.ones(len(frames))]
    for term in terms:
        spread = term.std()
        if spread > 0:
            columns.append((term - term.mean()) / spread)
    basis, _ = np.linalg.qr(np.column_stack(columns))

    residual = curves - basis @ (basis.T @ curves)
    scatter = residual.std(axis=0)
    total = curves.std(axis=0)
    trend_r2 = np.clip(1 - (scatter / np.maximum(total, 1e-9)) ** 2, 0, 1)

    magnitude = -2.5 * np.log10(np.nanmedian(flux, axis=0))
    typical = _typical_scatter(magnitude, scatter)
    excess = scatter / typical
    variability = _sigmas_above_typical(excess)

    n_stars = len(magnitude)
    transit = np.zeros(n_stars)
    depth, duration, centre, fraction = (np.zeros(n_stars) for _ in range(4))
    if hours is None:
        notes.append("Times are unreadable, so no dip search was made.")
    else:
        snr, depth, duration, centre, fraction = _box_search(
            residual, basis, hours[frames], typical
        )
        transit = _sigmas_above_typical(snr)

    blend_factor = 1.0 / (1.0 + measured["blend"])
    trend_factor = 1.0 - trend_r2 / 2.0
    score = np.maximum(transit, variability) * blend_factor * trend_factor

    candidates = []
    for k in np.argsort(score)[::-1]:
        full = np.full(n_frames, np.nan)
        full[frames] = np.where(affected[:, k], np.nan, curves[:, k])
        candidates.append(
            Candidate(
                x=float(measured["xy"][k, 0]), y=float(measured["xy"][k, 1]),
                magnitude=float(magnitude[k]), snr=float(measured["snr"][k]),
                curve=full, scatter=float(scatter[k]), excess=float(excess[k]),
                variability=float(variability[k]), transit=float(transit[k]),
                depth=float(depth[k]), duration_h=float(duration[k]),
                centre_h=float(centre[k]), blend=float(measured["blend"][k]),
                trend_r2=float(trend_r2[k]), score=float(score[k]),
                box_fraction=float(fraction[k]),
            )
        )
    all_hours = np.full(n_frames, np.nan) if hours is None else np.asarray(hours, float)
    return SearchResult(candidates, anchor, all_hours, measured["n_detected"], notes)


def read_airmass(headers: list) -> Optional[np.ndarray]:
    """Airmass per frame from ``AIRMASS``, else from the telescope altitude."""
    values = []
    for header in headers:
        value = header.get("AIRMASS")
        if value is None:
            altitude = header.get("TELALT", header.get("CENTALT", header.get("OBJCTALT")))
            if altitude is None:
                return None
            try:
                value = 1.0 / np.sin(np.radians(max(float(altitude), 5.0)))
            except ValueError:
                logger.warning("Unreadable altitude %r; airmass not used", altitude)
                return None
        try:
            values.append(float(value))
        except ValueError:
            logger.warning("Unreadable AIRMASS %r; airmass not used", value)
            return None
    return np.array(values) if values else None


def search_variables(
    stack: np.ndarray,
    alignment: Alignment,
    headers: list,
    saturation: Optional[float],
    annulus_inner: float = 12.0,
    annulus_outer: float = 20.0,
    progress: Callable[[int, int], None] | None = None,
) -> SearchResult:
    """Measure and score every usable star in an aligned sequence."""
    from photon.core.fits_loader import read_observation_times

    # A tighter aperture than for a single bright target suits faint field stars.
    radius = float(np.clip(1.8 * alignment.fwhm, 3.0, 8.0))
    measured = measure_stars(
        stack, alignment, saturation, radius,
        max(annulus_inner, radius + 2), max(annulus_outer, radius + 6), progress,
    )
    try:
        times = read_observation_times(headers).times
        hours = np.asarray((times - times[0]).to_value("hour"), dtype=float)
    except ValueError as exc:
        logger.warning("Times unreadable for the candidate search: %s", exc)
        hours = None
    return analyse(measured, hours, read_airmass(headers), len(stack), alignment.anchor)


# ── Catalog cross-match ─────────────────────────────────────────────────────


def cross_match(
    result: SearchResult,
    ra_deg: np.ndarray,
    dec_deg: np.ndarray,
    vsx: object,
    planets: object,
    radius_arcsec: float,
) -> int:
    """Label candidates with VSX variables and known planet hosts near them.

    Parameters
    ----------
    result : SearchResult
        Updated in place (``Candidate.match``).
    ra_deg, dec_deg : np.ndarray
        Sky position of each candidate, in the order of ``result.candidates``.
    vsx, planets : astropy.table.Table
        From :func:`photon.core.catalog.query_vsx` and
        :func:`photon.core.catalog.query_exoplanets`.
    radius_arcsec : float
        Match radius.

    Returns
    -------
    int
        Number of candidates matched.
    """
    import astropy.units as u
    from astropy.coordinates import SkyCoord

    stars = SkyCoord(ra_deg, dec_deg, unit="deg")
    labels: list[list[str]] = [[] for _ in result.candidates]
    for table, column, prefix in ((planets, "pl_name", "Planet"), (vsx, "name", "VSX")):
        if table is None or len(table) == 0:
            continue
        others = SkyCoord(
            np.asarray(table["ra"], float), np.asarray(table["dec"], float), unit="deg"
        )
        for row, other in enumerate(others):
            separation = stars.separation(other)
            nearest = int(np.argmin(separation))
            if separation[nearest] <= radius_arcsec * u.arcsec:
                label = f"{prefix}: {table[column][row]}"
                if prefix == "VSX" and str(table["type"][row]):
                    label += f" ({table['type'][row]})"
                labels[nearest].append(label)
    for candidate, found in zip(result.candidates, labels):
        candidate.match = "; ".join(found)
    return sum(bool(found) for found in labels)
