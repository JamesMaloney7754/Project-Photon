"""Candidate search on synthetic drifting frames with known signals."""

from __future__ import annotations

import logging

import numpy as np
import pytest
from astropy.io import fits
from astropy.table import Table

from photon.core.tracking import align_stack
from photon.core.variability import (
    VariabilityError,
    cross_match,
    find_hot_pixels,
    search_variables,
)

H, W, N = 260, 340, 90
DIPPER, PULSATOR, CROSSER = 0, 1, 2


def _field() -> tuple[np.ndarray, np.ndarray]:
    """Forty well-separated stars with amplitudes."""
    rng = np.random.default_rng(11)
    stars: list[np.ndarray] = []
    while len(stars) < 40:
        p = rng.uniform([50, 50], [W - 70, H - 50])
        if all(np.hypot(*(p - q)) > 16 for q in stars):
            stars.append(p)
    amps = rng.uniform(500, 2500, 40)
    amps[[DIPPER, PULSATOR, CROSSER]] = 2000, 1800, 1500
    return np.array(stars), amps


STARS, AMPS = _field()
DRIFT = np.column_stack([np.linspace(0, 40, N), np.linspace(0, 12, N)])
# A hot pixel where the crossing star passes around frame 45.
HOT = np.rint(STARS[CROSSER] + DRIFT[45] + [1, 0]).astype(int)


def _sequence(dip: float = 0.05, hot_value: float = 900.0) -> tuple[np.ndarray, list]:
    rng = np.random.default_rng(5)
    ys, xs = np.mgrid[:H, :W]
    frames, headers = [], []
    for i in range(N):
        flux = AMPS.copy()
        if 30 <= i < 60:
            flux[DIPPER] *= 1 - dip
        flux[PULSATOR] *= 1 + 0.15 * np.sin(2 * np.pi * i / 25)
        image = rng.normal(100.0, 2.0, (H, W))
        for (x, y), amp in zip(STARS + DRIFT[i], flux):
            image += amp * np.exp(-((xs - x) ** 2 + (ys - y) ** 2) / (2 * 1.5**2))
        image += rng.normal(0, np.sqrt(np.clip(image - 100, 0, None) / 40))
        image[HOT[1], HOT[0]] += hot_value
        frames.append(image)
        minutes = i * 3
        headers.append(fits.Header({
            "DATE-OBS": f"2020-01-01T{minutes // 60:02d}:{minutes % 60:02d}:00",
            "EXPTIME": 60.0,
            "TELALT": 70.0 - 0.3 * i,
        }))
    return np.array(frames), headers


@pytest.fixture(scope="module")
def searched():
    stack, headers = _sequence()
    alignment = align_stack(stack, fwhm=3.5)
    return stack, headers, alignment, search_variables(stack, alignment, headers, None)


def test_known_signals_rank_first(searched) -> None:
    result = searched[3]
    ranks = {k: result.rank_near(*STARS[k]) for k in (DIPPER, PULSATOR)}
    assert set(ranks.values()) == {1, 2}, ranks
    dipper = result.candidates[ranks[DIPPER] - 1]
    assert dipper.kind == "dip"
    assert dipper.depth == pytest.approx(0.056, abs=0.015)
    assert dipper.duration_h == pytest.approx(1.5, abs=0.5)
    assert dipper.centre_h == pytest.approx(44.5 * 3 / 60, abs=0.25)


def test_hot_pixel_does_not_make_a_candidate(searched) -> None:
    stack, *_, result = searched
    assert any(np.hypot(*(p - HOT)) < 1 for p in find_hot_pixels(stack))
    crosser = result.candidates[result.rank_near(*STARS[CROSSER]) - 1]
    assert np.isnan(crosser.curve).any()  # the spoiled frames are left out
    assert np.nanmax(np.abs(crosser.curve)) < 0.05
    assert result.rank_near(*STARS[CROSSER]) > 2


def test_star_cores_are_not_called_hot_when_nothing_drifts() -> None:
    stack, _ = _sequence(hot_value=0.0)
    still = np.repeat(stack[:1], 10, axis=0)
    assert len(find_hot_pixels(still)) == 0


def test_too_few_frames_is_explained(searched) -> None:
    stack, headers, *_ = searched
    short = align_stack(stack[:8], fwhm=3.5)
    with pytest.raises(VariabilityError, match="matched frames"):
        search_variables(stack[:8], short, headers[:8], None)


def test_cross_match_labels_the_right_star(searched) -> None:
    result = searched[3]
    ra = 30.0 + np.array([c.x for c in result.candidates]) / 700
    dec = 40.0 + np.array([c.y for c in result.candidates]) / 700
    vsx = Table({"name": ["V1"], "type": ["EA"], "ra": [ra[1] + 1e-4], "dec": [dec[1]]})
    planets = Table({"pl_name": ["X b"], "ra": [ra[0]], "dec": [dec[0]]})
    assert cross_match(result, ra, dec, vsx, planets, 10.0) == 2
    assert result.candidates[0].match == "Planet: X b"
    assert result.candidates[1].match == "VSX: V1 (EA)"


def test_search_from_the_window_and_click_a_row(searched, qtbot, monkeypatch) -> None:
    pytest.importorskip("pytestqt")
    from photon.ui.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_check_solver_installation", lambda self: None)
    window = MainWindow()
    qtbot.addWidget(window)
    stack, headers, alignment, _ = searched
    window.session.image_stack = stack
    window.session.headers = headers
    window.session.alignment = alignment
    window._show_frame(0)

    window._star_table._search_btn.click()
    dialog = window._variability_dialog
    qtbot.waitUntil(dialog.isVisible, timeout=60000)
    assert window._star_table._search_btn.isEnabled()
    assert "No plate solution" in dialog.notes.text()
    assert dialog.table.rowCount() >= 30

    window._show_frame(20)
    dialog.table.cellClicked.emit(0, 0)
    first = dialog._rows[0]
    assert window.session.reference_frame == 20
    assert window.session.target_xy == pytest.approx(
        (first.x + DRIFT[20, 0], first.y + DRIFT[20, 1]), abs=0.7
    )
    logging.getLogger("photon").removeHandler(window._status_handler)
