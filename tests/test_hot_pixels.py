"""Hot pixels in Run Aperture Photometry: flagged with a reason, never discarded."""

from __future__ import annotations

import numpy as np

from photon.core.photometry import build_light_curve, run_aperture_photometry

TARGET = (40.0, 50.0)
COMPARISONS = [(100.0, 50.0), (100.0, 100.0)]
N_FRAMES = 40


def _sequence(hot: bool) -> tuple[np.ndarray, np.ndarray]:
    """Stars drifting 1 px per frame; a hot pixel lies in the target's path."""
    rng = np.random.default_rng(3)
    yy, xx = np.mgrid[0:140, 0:160]
    stack = rng.normal(100.0, 3.0, (N_FRAMES, 140, 160))
    positions = np.zeros((N_FRAMES, 3, 2))
    for i in range(N_FRAMES):
        positions[i] = np.array([TARGET] + COMPARISONS) + (1.0 * i, 0.0)
        for x, y in positions[i]:
            stack[i] += 3000.0 * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 1.8**2))
    if hot:
        stack[:, 56, 60] += 900.0  # 6 px below the target around frame 20
    return stack, positions


def _run(stack: np.ndarray, positions: np.ndarray) -> dict:
    return run_aperture_photometry(stack, TARGET, COMPARISONS, positions=positions)


def test_clean_sequence_flags_nothing() -> None:
    result = _run(*_sequence(hot=False))
    assert not any(result["hot_reasons"])


def test_affected_frames_are_measured_and_explained() -> None:
    result = _run(*_sequence(hot=True))
    bad = [i for i, reason in enumerate(result["hot_reasons"]) if reason]
    assert 20 in bad and 0 not in bad and N_FRAMES - 1 not in bad
    assert "target" in result["hot_reasons"][20]
    assert np.isfinite(result["differential_mag"]).all()
    assert result["scatter"] < result["scatter_all"]


def test_light_curve_flags_them_unless_the_user_keeps_them() -> None:
    result = _run(*_sequence(hot=True))
    kwargs = {"frame_reasons": result["frame_reasons"], "hot_reasons": result["hot_reasons"]}
    table = build_light_curve(result["differential_mag"], None, **kwargs)
    assert table["flagged"][20]
    assert "hot pixels" in table["reason"][20]

    kept = build_light_curve(result["differential_mag"], None, unflagged={20}, **kwargs)
    assert not kept["flagged"][20]
    assert kept["hot_pixel"][20]
