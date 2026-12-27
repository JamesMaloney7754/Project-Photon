"""Turn typed coordinates or an object name into a star position."""

from __future__ import annotations

import logging
import re

import astropy.units as u
import numpy as np
from astropy.coordinates import SkyCoord

from photon.core.star_detector import snap_to_nearest_star
from photon.core.tracking import recentre

logger = logging.getLogger(__name__)

_MIN_SNAP_PX = 5.0
_DECIMAL = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)$")


def snap_radius(fwhm: float) -> float:
    """How far from a typed position a star may be, in pixels."""
    return max(_MIN_SNAP_PX, 2.0 * fwhm)


def parse_radec(ra_text: str, dec_text: str) -> SkyCoord:
    """Read RA and Dec given in degrees or sexagesimal.

    A plain decimal RA is in **degrees**.  A sexagesimal RA (``02:04:10.3``,
    ``02 04 10.3`` or ``2h04m10.3s``) is in **hours**.  Dec is always degrees.

    Raises
    ------
    ValueError
        If either value cannot be read or is out of range.
    """
    ra_text, dec_text = ra_text.strip(), dec_text.strip().replace("−", "-")
    if not ra_text or not dec_text:
        raise ValueError("Enter both RA and Dec.")
    try:
        if _DECIMAL.match(ra_text):
            ra, ra_unit = float(ra_text), u.deg
            if not 0.0 <= ra < 360.0:
                raise ValueError("RA in degrees must be between 0 and 360.")
        else:
            ra, ra_unit = ra_text, u.hourangle
        dec = float(dec_text) if _DECIMAL.match(dec_text) else dec_text
        return SkyCoord(ra, dec, unit=(ra_unit, u.deg), frame="icrs")
    except ValueError as exc:
        raise ValueError(f"Could not read RA {ra_text!r}, Dec {dec_text!r}: {exc}") from exc


def resolve_name(name: str) -> tuple[SkyCoord, str]:
    """Look *name* up in SIMBAD and return ``(position, SIMBAD main id)``.

    Makes a network request: call from a worker.

    Raises
    ------
    LookupError
        If SIMBAD does not know the name.
    ConnectionError
        If SIMBAD could not be reached.
    """
    from astroquery.simbad import Simbad

    name = name.strip()
    if not name:
        raise LookupError("Enter an object name.")
    try:
        table = Simbad().query_object(name)
    except Exception as exc:  # astroquery and pyvo raise many unrelated types
        first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
        raise ConnectionError(f"SIMBAD could not be reached: {first_line}") from exc
    if table is None or len(table) == 0:
        raise LookupError(f"SIMBAD has no object called {name!r}.")

    columns = {c.lower(): c for c in table.colnames}
    ra, dec = table[columns["ra"]][0], table[columns["dec"]][0]
    if np.ma.is_masked(ra) or np.ma.is_masked(dec):
        raise LookupError(f"SIMBAD has no coordinates for {name!r}.")
    # Older astroquery returns sexagesimal strings; newer returns degrees.
    unit = (u.hourangle, u.deg) if isinstance(ra, str) else (u.deg, u.deg)
    main_id = columns.get("main_id")
    label = str(table[main_id][0]) if main_id else name
    return SkyCoord(ra, dec, unit=unit), label


def star_at(
    image: np.ndarray, xy: tuple[float, float], fwhm: float, stars: object = None
) -> tuple[float, float] | None:
    """Return the star at, or within a few pixels of, *xy*; else ``None``."""
    radius = snap_radius(fwhm)
    height, width = image.shape
    if not (0 <= xy[0] <= width - 1 and 0 <= xy[1] <= height - 1):
        return None
    x, y, found = recentre(image, xy, fwhm)
    if found and np.hypot(x - xy[0], y - xy[1]) <= radius:
        return x, y
    row = snap_to_nearest_star(*xy, stars, max_distance_px=radius)
    if row is None:
        return None
    return float(stars["x_centroid"][row]), float(stars["y_centroid"][row])
