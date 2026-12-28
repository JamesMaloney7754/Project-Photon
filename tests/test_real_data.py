"""Acceptance checks on the EXOTIC HAT-P-32 b sample set.

Skipped unless ``PHOTON_SAMPLE_DIR`` points at the ``HatP32Dec202017`` folder of
https://github.com/rzellem/EXOTIC_sampledata (kept outside this repository).
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pytest
from astropy.time import Time

from photon.core.fits_loader import load_fits_sequence, read_observation_times
from photon.core.photometry import run_aperture_photometry
from photon.core.star_detector import detect_stars, select_comparison_stars
from photon.core.tracking import (
    align_stack,
    count_saturated_frames,
    locate_star,
    saturation_level,
    screen_comparisons,
    track_positions,
)

SAMPLE_DIR = os.environ.get("PHOTON_SAMPLE_DIR")
pytestmark = pytest.mark.skipif(not SAMPLE_DIR, reason="PHOTON_SAMPLE_DIR is not set")

TARGET = (423.0, 286.0)
LISTED_COMPARISONS = [(464.0, 182.0), (490.0, 304.0), (415.0, 343.0)]
MID_TRANSIT = Time("2017-12-20T05:08:00", scale="utc")


@pytest.fixture(scope="module")
def data() -> dict:
    paths = sorted(p for p in Path(SAMPLE_DIR).iterdir() if p.suffix.lower() == ".fits")
    stack, headers = load_fits_sequence(paths)
    info = read_observation_times(headers)
    return {
        "stack": stack,
        "times": info.times,
        "warnings": info.warnings,
        "alignment": align_stack(stack),
        "saturation": saturation_level(stack, headers),
    }


def _light_curve(data: dict, comparisons: list) -> tuple[float, float, np.ndarray]:
    """Return ``(depth, out-of-transit scatter, differential magnitudes)``."""
    xy, reasons = track_positions(data["stack"], data["alignment"], [TARGET] + comparisons)
    mags = run_aperture_photometry(
        data["stack"], TARGET, comparisons, positions=xy, skip_reasons=reasons
    )["differential_mag"]
    hours = (data["times"] - MID_TRANSIT).to_value("hour")
    inside = (np.abs(hours) < 1.2) & np.isfinite(mags)
    outside = (np.abs(hours) > 1.6) & np.isfinite(mags)
    depth = float(np.median(mags[inside]) - np.median(mags[outside]))
    return depth, float(np.std(mags[outside])), mags


def _box_fit(hours: np.ndarray, mags: np.ndarray) -> tuple[float, float, float]:
    """Least-squares box dip: ``(centre, duration, depth)`` in hours and mag.

    The search is over the whole night, so it does not assume where the dip is.
    """
    best = (np.inf, 0.0, 0.0, 0.0)
    for centre in np.arange(-2.0, 2.01, 0.05):
        for duration in np.arange(1.0, 5.01, 0.1):
            inside = np.abs(hours - centre) < duration / 2
            if inside.sum() < 10 or (~inside).sum() < 20:
                continue
            residual = (
                np.sum((mags[inside] - mags[inside].mean()) ** 2)
                + np.sum((mags[~inside] - mags[~inside].mean()) ** 2)
            )
            if residual < best[0]:
                best = (residual, centre, duration, mags[inside].mean() - mags[~inside].mean())
    return float(best[1]), float(best[2]), float(best[3])


def test_every_frame_has_a_time(data: dict) -> None:
    assert len(data["times"]) == 142
    assert data["warnings"] == []
    assert data["times"][0].isot == "2017-12-20T01:34:13.317"


def test_listed_stars_can_be_selected(data: dict) -> None:
    stars = detect_stars(data["stack"][0])
    for position in [TARGET] + LISTED_COMPARISONS:
        found = locate_star(data["stack"][0], position, stars.meta["fwhm"], stars)
        assert found == pytest.approx(position, abs=1.0)
        assert np.hypot(
            stars["x_centroid"] - position[0], stars["y_centroid"] - position[1]
        ).min() < 1.0


def test_apertures_stay_on_the_same_stars(data: dict) -> None:
    positions = [TARGET] + LISTED_COMPARISONS
    xy, reasons = track_positions(data["stack"], data["alignment"], positions)
    assert data["alignment"].unmatched() == []
    for k in range(len(positions)):
        # Each aperture must sit where the frame's star pattern says the star is.
        for i, reason in enumerate(reasons):
            if not reason:
                predicted = data["alignment"].transform(positions, 0, i)[k]
                assert np.hypot(*(xy[i, k] - predicted)) < 2.0, (i, k)


def test_automatic_comparisons_are_usable(data: dict) -> None:
    stars = detect_stars(data["stack"][0])
    candidates = select_comparison_stars(
        stars, *TARGET, max_stars=200, image_shape=data["stack"].shape[1:],
        edge_margin_px=20, saturation_fraction=None,
    )
    accepted, _ = screen_comparisons(
        data["stack"], data["alignment"],
        list(zip(candidates["x_centroid"], candidates["y_centroid"])),
        saturation=data["saturation"], max_stars=10,
    )
    assert len(accepted) >= 3
    for position in accepted:
        assert count_saturated_frames(
            data["stack"], data["alignment"], position, 0, data["saturation"]
        ) == 0
    depth, scatter, mags = _light_curve(data, accepted)
    print(f"\nauto comparisons ({len(accepted)}): depth {depth:.4f} mag, scatter {scatter:.4f}")
    assert np.isfinite(mags).all()

    centre, duration, box_depth = _box_fit((data["times"] - MID_TRANSIT).to_value("hour"), mags)
    print(
        f"box fit: centre {centre * 60:+.0f} min from 05:08 UT, "
        f"duration {duration:.1f} h, depth {box_depth:.4f} mag"
    )
    assert abs(centre) < 0.5
    assert 2.0 < duration < 4.0
    assert box_depth > 0


def test_transit_dip_with_listed_comparisons(data: dict) -> None:
    depth, scatter, _ = _light_curve(data, LISTED_COMPARISONS)
    print(f"\nlisted comparisons: depth {depth:.4f} mag, out-of-transit scatter {scatter:.4f}")
    assert depth > 0


def test_hot_pixel_frames_are_a_minority_and_lower_the_scatter(data: dict) -> None:
    stars = detect_stars(data["stack"][0])
    candidates = select_comparison_stars(
        stars, *TARGET, max_stars=200, image_shape=data["stack"].shape[1:],
        edge_margin_px=20, saturation_fraction=None,
    )
    accepted, _ = screen_comparisons(
        data["stack"], data["alignment"],
        list(zip(candidates["x_centroid"], candidates["y_centroid"])),
        saturation=data["saturation"], max_stars=10,
    )
    xy, reasons = track_positions(data["stack"], data["alignment"], [TARGET] + accepted)
    result = run_aperture_photometry(
        data["stack"], TARGET, accepted, positions=xy, skip_reasons=reasons
    )
    count = sum(map(bool, result["hot_reasons"]))
    print(
        f"\nhot pixels: {count} frames flagged, scatter "
        f"{result['scatter_all']:.4f} -> {result['scatter']:.4f} mag"
    )
    assert 0 < count < len(data["stack"]) // 2
    assert result["scatter"] < result["scatter_all"]
