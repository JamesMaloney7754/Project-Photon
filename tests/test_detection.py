"""FWHM estimation, trailed stars, clicking and comparison screening."""

from __future__ import annotations

import numpy as np
import pytest

from photon.core.star_detector import detect_stars, estimate_fwhm
from photon.core.tracking import (
    align_stack,
    locate_star,
    saturation_level,
    screen_comparisons,
)

H, W = 200, 260


def _image(stars: list[tuple], seed: int = 0) -> np.ndarray:
    """Render ``(x, y, amplitude, sigma_x, sigma_y)`` stars on noise."""
    rng = np.random.default_rng(seed)
    image = rng.normal(100.0, 2.0, (H, W))
    ys, xs = np.mgrid[:H, :W]
    for x, y, amp, sx, sy in stars:
        image += amp * np.exp(-((xs - x) ** 2 / (2 * sx**2) + (ys - y) ** 2 / (2 * sy**2)))
    return image


def _field(sx: float, sy: float) -> list[tuple]:
    rng = np.random.default_rng(3)
    return [
        (x, y, amp, sx, sy)
        for x, y, amp in zip(
            rng.uniform(30, 230, 20), rng.uniform(30, 170, 20), rng.uniform(300, 2000, 20)
        )
    ]


@pytest.mark.parametrize("sigma", [0.9, 1.6, 2.5])
def test_fwhm_is_measured(sigma: float) -> None:
    assert estimate_fwhm(_image(_field(sigma, sigma))) == pytest.approx(2.355 * sigma, rel=0.2)


def test_trailed_star_is_detected() -> None:
    stars = _field(0.9, 0.9) + [(200.0, 100.0, 600.0, 1.7, 0.6)]
    found = detect_stars(_image(stars))
    distance = np.hypot(found["x_centroid"] - 200, found["y_centroid"] - 100)
    assert distance.min() < 0.5


def test_hot_pixel_is_not_a_star() -> None:
    image = _image(_field(1.0, 1.0))
    image[15, 15] += 900
    found = detect_stars(image)
    assert np.hypot(found["x_centroid"] - 15, found["y_centroid"] - 15).min() > 3


def test_click_keeps_the_faint_star_beside_a_bright_one() -> None:
    image = _image([(100.0, 100.0, 200.0, 1.0, 1.0), (111.0, 100.0, 3000.0, 1.0, 1.0)])
    x, y = locate_star(image, (101.0, 99.0), fwhm=2.4, stars=detect_stars(image, fwhm=2.4))
    assert (x, y) == pytest.approx((100.0, 100.0), abs=0.3)


def test_click_on_empty_sky_selects_nothing() -> None:
    image = _image([(111.0, 100.0, 3000.0, 1.0, 1.0)])
    stars = detect_stars(image, fwhm=2.4)
    assert locate_star(image, (100.0, 100.0), fwhm=2.4, stars=stars) is None


def test_comparisons_must_be_unsaturated_and_stay_in_frame() -> None:
    base = [
        (60.0, 60.0, 800.0),
        (130.0, 90.0, 900.0),
        (150.0, 140.0, 3900.0),  # saturates on the second frame
        (235.0, 120.0, 700.0),   # leaves the image when the field shifts
        (90.0, 150.0, 1000.0),
        (180.0, 50.0, 600.0),
    ]
    frames = []
    for seed, (dx, gain) in enumerate([(0, 0.5), (12, 1.05)]):
        stars = [(x + dx, y, a * gain if a > 3000 else a, 1.2, 1.2) for x, y, a in base]
        frames.append(np.clip(_image(stars, seed), None, 4095))
    stack = np.array(frames)
    assert saturation_level(stack) == 4095

    positions = [(x, y) for x, y, _ in base]
    accepted, reasons = screen_comparisons(
        stack, align_stack(stack), positions, margin=15, saturation=4095
    )
    assert accepted == [positions[i] for i in (0, 1, 4, 5)]
    assert reasons[2].startswith("saturated")
    assert reasons[3].startswith("leaves the image")
