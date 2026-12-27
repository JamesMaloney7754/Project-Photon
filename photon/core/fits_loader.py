"""FITS ingestion module.

Loads sequences of calibrated FITS files from disk and returns stacked numpy
arrays suitable for photometry and astrometry pipelines.  All I/O is
synchronous; call these functions from a worker thread, never from the UI
thread.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from astropy.io import fits
from astropy.stats import sigma_clipped_stats
from astropy.time import Time, TimeDelta

logger = logging.getLogger(__name__)


def load_fits_sequence(paths: list[Path]) -> tuple[np.ndarray, list]:
    """Load a sequence of calibrated FITS files into a 3-D numpy array.

    Parameters
    ----------
    paths : list[Path]
        Ordered list of FITS file paths.  All files must have identical
        spatial dimensions.

    Returns
    -------
    image_stack : np.ndarray
        Array of shape ``(N, height, width)`` with dtype ``float64``.
    headers : list of astropy.io.fits.Header
        One header per frame, preserving all original keywords.

    Raises
    ------
    ValueError
        If *paths* is empty or frames have inconsistent spatial dimensions.
    FileNotFoundError
        If any path does not exist.
    OSError
        If any file cannot be opened as a valid FITS file.
    """
    if not paths:
        raise ValueError("load_fits_sequence requires at least one path.")

    frames: list[np.ndarray] = []
    headers: list[fits.Header] = []
    reference_shape: tuple[int, int] | None = None

    for path in paths:
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(f"FITS file not found: {path}")

        logger.debug("Loading %s", path)
        with fits.open(path, memmap=False) as hdul:
            hdul.verify("silentfix")
            data, header = _extract_image_and_header(hdul)

        data = data.astype(np.float64)

        if reference_shape is None:
            reference_shape = data.shape
        elif data.shape != reference_shape:
            raise ValueError(
                f"Frame dimension mismatch: expected {reference_shape}, "
                f"got {data.shape} for {path.name}"
            )

        frames.append(data)
        headers.append(header)
        logger.info("Loaded %s — shape %s", path.name, data.shape)

    image_stack = np.stack(frames, axis=0)
    logger.info(
        "Loaded sequence of %d frame(s), stack shape %s", len(frames), image_stack.shape
    )
    return image_stack, headers


def _extract_image_and_header(hdul: fits.HDUList) -> tuple[np.ndarray, fits.Header]:
    """Return the first usable 2-D image array and its header from *hdul*.

    Parameters
    ----------
    hdul : fits.HDUList
        Open HDU list.

    Returns
    -------
    tuple[np.ndarray, fits.Header]
        Pixel data and FITS header.

    Raises
    ------
    ValueError
        If no 2-D image HDU is found.
    """
    # Primary HDU first
    if hdul[0].data is not None and hdul[0].data.ndim == 2:
        return hdul[0].data, hdul[0].header

    # For 3-D primary (e.g. RGB cube), use first plane
    if hdul[0].data is not None and hdul[0].data.ndim == 3:
        return hdul[0].data[0], hdul[0].header

    # Search extensions
    for hdu in hdul[1:]:
        if isinstance(hdu, (fits.ImageHDU, fits.CompImageHDU)):
            if hdu.data is not None and hdu.data.ndim >= 2:
                data = hdu.data if hdu.data.ndim == 2 else hdu.data[0]
                return data, hdu.header

    raise ValueError("No 2-D image data found in any HDU.")


@dataclass
class ObservationTimes:
    """Mid-exposure times for a sequence, plus anything the user should know.

    Attributes
    ----------
    times : astropy.time.Time
        Mid-exposure time of each frame, UTC.
    warnings : list[str]
        Human-readable caveats, e.g. frames without an exposure time.
    """

    times: Time
    warnings: list[str] = field(default_factory=list)


def parse_date_obs(value: str, time_value: str | None = None) -> datetime:
    """Parse a FITS ``DATE-OBS`` string into a naive UTC ``datetime``.

    Parameters
    ----------
    value : str
        ISO 8601 date-time, with an optional ``Z`` or ``+HHMM`` / ``+HH:MM``
        offset.  A value without an offset is taken to be UTC, as the FITS
        standard specifies.
    time_value : str or None
        ``TIME-OBS`` string, used when *value* holds only a date.

    Returns
    -------
    datetime
        Naive ``datetime`` in UTC.

    Raises
    ------
    ValueError
        If the string cannot be parsed or has no time of day.
    """
    text = str(value).strip()
    if "T" not in text and " " not in text:
        if not time_value:
            raise ValueError(f"DATE-OBS {text!r} has no time of day and there is no TIME-OBS.")
        text = f"{text}T{str(time_value).strip()}"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _exposure_seconds(header: fits.Header) -> float | None:
    """Return the exposure time in seconds, or ``None`` if it is not recorded."""
    for key in ("EXPTIME", "EXPOSURE"):
        value = header.get(key)
        if value is None:
            continue
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            logger.debug("Unreadable %s value %r", key, value)
            continue
        if seconds >= 0:
            return seconds
    return None


def read_observation_times(headers: list) -> ObservationTimes:
    """Read the mid-exposure time (start + exposure / 2) of every frame.

    The first of ``DATE-OBS``, ``JD`` and ``MJD`` present in the first header
    is used for all frames.  Each is taken to mark the start of the exposure.

    Parameters
    ----------
    headers : list of astropy.io.fits.Header
        One header per frame.

    Returns
    -------
    ObservationTimes
        Times in UTC and any warnings.

    Raises
    ------
    ValueError
        If no recognised time keyword is found, or a frame's value is missing
        or unreadable.
    """
    if not headers:
        raise ValueError("headers list is empty.")

    keyword = next((k for k in ("DATE-OBS", "JD", "MJD") if k in headers[0]), None)
    if keyword is None:
        raise ValueError("No recognised time keyword (DATE-OBS, JD, MJD) found in headers.")

    values: list = []
    for index, header in enumerate(headers):
        raw = header.get(keyword)
        if raw is None or raw == "":
            raise ValueError(f"{keyword} is missing or empty in frame {index + 1}.")
        try:
            if keyword == "DATE-OBS":
                values.append(parse_date_obs(raw, header.get("TIME-OBS")))
            else:
                values.append(float(raw))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Unreadable {keyword} in frame {index + 1}: {exc}") from exc

    time_format = {"DATE-OBS": "datetime", "JD": "jd", "MJD": "mjd"}[keyword]
    start = Time(values, format=time_format, scale="utc")

    exposures = [_exposure_seconds(h) for h in headers]
    half = np.array([0.0 if e is None else e / 2.0 for e in exposures])
    warnings: list[str] = []
    missing = sum(e is None for e in exposures)
    if missing:
        warnings.append(
            f"{missing} frame(s) have no EXPTIME; their times mark the exposure start."
        )

    mid = start + TimeDelta(half, format="sec")
    mid.format = "isot"
    logger.debug("Read %d timestamps from %s", len(values), keyword)
    return ObservationTimes(times=mid, warnings=warnings)


def get_observation_times(headers: list) -> Time:
    """Return only the mid-exposure times; see :func:`read_observation_times`."""
    return read_observation_times(headers).times


def summarize_sequence(paths: list[Path], stack: np.ndarray, headers: list) -> dict:
    """Return a dict of human-readable metadata about a loaded FITS sequence.

    Parameters
    ----------
    paths : list[Path]
        Ordered list of FITS file paths (same order as *stack* and *headers*).
    stack : np.ndarray
        Image stack of shape ``(N, height, width)``.
    headers : list of astropy.io.fits.Header
        One header per frame.

    Returns
    -------
    dict
        Dictionary with keys:

        ``n_frames``
            Number of frames.
        ``dimensions``
            String ``"height × width"`` in pixels.
        ``filter``
            Value of the ``FILTER`` header keyword, or ``"unknown"`` if absent.
        ``date_range``
            String ``"start → end"`` in ISO format, or ``"unknown"`` if no time
            keyword is present.
        ``median_sky``
            Sigma-clipped median background estimate (ADU) from the first frame,
            as a float rounded to 2 decimal places.
    """
    n, height, width = stack.shape
    first_header = headers[0] if headers else {}

    filter_name = first_header.get("FILTER", "unknown") if headers else "unknown"

    # Date range
    date_range = "unknown"
    try:
        times = get_observation_times(headers)
        if len(times) == 1:
            date_range = times[0].isot
        else:
            date_range = f"{times[0].isot} → {times[-1].isot}"
    except ValueError as exc:
        logger.warning("Observation times could not be read: %s", exc)

    # Sigma-clipped background estimate from first frame
    _, median, _ = sigma_clipped_stats(stack[0], sigma=3.0)

    return {
        "n_frames": n,
        "dimensions": f"{height} × {width}",
        "filter": str(filter_name),
        "date_range": date_range,
        "median_sky": round(float(median), 2),
    }
