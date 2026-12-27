"""Star tracking on synthetic drifting, rotating and flipped frames."""

from __future__ import annotations

import numpy as np
import pytest

from photon.core.photometry import build_light_curve, run_aperture_photometry
from photon.core.tracking import align_stack, recentre, track_positions

H, W = 240, 320
_RNG = np.random.default_rng(1)
STARS = np.column_stack([_RNG.uniform(70, 250, 25), _RNG.uniform(60, 180, 25)])
AMPS = _RNG.uniform(300, 3000, 25)


def _move(points: np.ndarray, dx: float, dy: float, angle: float) -> np.ndarray:
    centre = np.array([W / 2, H / 2])
    a = np.radians(angle)
    rot = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]])
    return (points - centre) @ rot.T + centre + [dx, dy]


def _frame(dx: float = 0, dy: float = 0, angle: float = 0, seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    image = rng.normal(100.0, 2.0, (H, W))
    ys, xs = np.mgrid[:H, :W]
    for (x, y), amp in zip(_move(STARS, dx, dy, angle), AMPS):
        image += amp * np.exp(-((xs - x) ** 2 + (ys - y) ** 2) / (2 * 1.5**2))
    return image


# shift, rotation, meridian flip (180°)
MOTIONS = [(0, 0, 0), (25, -12, 0), (-30, 8, 3.0), (5, 4, 180.0)]


@pytest.fixture(scope="module")
def stack() -> np.ndarray:
    return np.array([_frame(*m, seed=i) for i, m in enumerate(MOTIONS)])


def test_positions_follow_the_stars(stack: np.ndarray) -> None:
    original = stack.copy()
    alignment = align_stack(stack, fwhm=3.5)
    assert alignment.unmatched() == []
    chosen = [tuple(STARS[0]), tuple(STARS[1])]
    xy, reasons = track_positions(stack, alignment, chosen, margin=20)
    for i, motion in enumerate(MOTIONS):
        assert reasons[i] == ""
        np.testing.assert_allclose(xy[i], _move(np.array(chosen), *motion), atol=0.5)
    np.testing.assert_array_equal(stack, original)  # pixels are never resampled


def test_reference_need_not_be_the_first_frame(stack: np.ndarray) -> None:
    alignment = align_stack(stack, fwhm=3.5)
    on_frame_2 = _move(STARS[:2], *MOTIONS[2])
    xy, _ = track_positions(stack, alignment, list(on_frame_2), reference_frame=2)
    np.testing.assert_allclose(xy[0], STARS[:2], atol=0.5)


def test_bad_frames_are_skipped_with_a_reason(stack: np.ndarray) -> None:
    blank = np.random.default_rng(5).normal(100.0, 2.0, (H, W))
    frames = np.array([stack[0], blank, _frame(100, 0, seed=9), stack[1]])
    alignment = align_stack(frames, fwhm=3.5)
    assert alignment.unmatched() == [1]

    right_most = tuple(STARS[np.argmax(STARS[:, 0])])
    left_most = tuple(STARS[np.argmin(STARS[:, 0])])
    xy, reasons = track_positions(frames, alignment, [left_most, right_most], margin=20)
    assert reasons[0] == "" and reasons[3] == ""
    assert reasons[1].startswith("not matched")
    assert "leaves the image (comparison 1)" in reasons[2]

    result = run_aperture_photometry(
        frames, left_most, [right_most], positions=xy, skip_reasons=reasons,
        aperture_radius=5, annulus_inner=8, annulus_outer=14,
    )
    assert np.isnan(result["differential_mag"][[1, 2]]).all()
    assert np.isfinite(result["differential_mag"][[0, 3]]).all()
    table = build_light_curve(
        result["differential_mag"], None, frame_reasons=result["frame_reasons"]
    )
    assert list(table["flagged"]) == [False, True, True, False]
    assert table["reason"][1].startswith("not matched")


def test_recentre_reports_empty_sky() -> None:
    sky = np.random.default_rng(2).normal(100.0, 2.0, (50, 50))
    assert recentre(sky, (25.0, 25.0), 3.0) == (25.0, 25.0, False)
