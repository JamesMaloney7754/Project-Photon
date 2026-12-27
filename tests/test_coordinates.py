"""Selecting a star by pixel, RA/Dec or name."""

from __future__ import annotations

import logging

import numpy as np
import pytest
from astropy.table import Table
from astropy.wcs import WCS

from photon.core.catalog import query_simbad
from photon.core.coordinates import parse_radec, resolve_name, star_at
from photon.core.star_detector import detect_stars
from tests.test_tracking import MOTIONS, STARS, H, W, _frame, _move


@pytest.mark.parametrize(
    "ra,dec",
    [
        ("31.042761", "46.687851"),
        ("02:04:10.263", "+46:41:16.26"),
        ("02 04 10.263", "46 41 16.26"),
        ("2h04m10.263s", "46d41m16.26s"),
    ],
)
def test_radec_formats_agree(ra: str, dec: str) -> None:
    position = parse_radec(ra, dec)
    assert position.ra.deg == pytest.approx(31.042761, abs=1e-4)
    assert position.dec.deg == pytest.approx(46.687851, abs=1e-4)


@pytest.mark.parametrize("ra,dec", [("", "1"), ("abc", "1"), ("400", "1"), ("10", "95")])
def test_bad_radec_is_explained(ra: str, dec: str) -> None:
    with pytest.raises(ValueError):
        parse_radec(ra, dec)


def test_star_at_snaps_only_within_a_few_pixels() -> None:
    image = _frame(seed=1)
    stars = detect_stars(image, fwhm=3.5)
    x, y = STARS[1]
    assert star_at(image, (x + 3, y - 2), 3.5, stars) == pytest.approx((x, y), abs=0.5)
    assert star_at(image, (15.0, 15.0), 3.5, stars) is None
    assert star_at(image, (-5.0, 15.0), 3.5, stars) is None


class _FakeSimbad:
    """Stands in for astroquery.simbad.Simbad; no network."""

    table: Table | None = None

    def add_votable_fields(self, *fields: str) -> None:
        self.fields = fields

    def query_object(self, name: str) -> Table | None:
        if isinstance(self.table, Exception):
            raise self.table
        return self.table

    def query_region(self, *args: object, **kwargs: object) -> Table | None:
        return self.table


def test_resolve_name_and_cone_search_use_current_column_names(monkeypatch) -> None:
    from astroquery import simbad

    monkeypatch.setattr(simbad, "Simbad", _FakeSimbad)
    _FakeSimbad.table = Table(
        {"main_id": ["HAT-P-32"], "ra": [31.0428], "dec": [46.6879], "otype": ["*"], "V": [11.4]}
    )
    position, label = resolve_name("hat-p-32")
    assert label == "HAT-P-32" and position.ra.deg == pytest.approx(31.0428)
    cone = query_simbad(position, 5.0)
    assert list(cone["name"]) == ["HAT-P-32"] and cone["ra"][0] == pytest.approx(31.0428)

    _FakeSimbad.table = None
    with pytest.raises(LookupError, match="no object"):
        resolve_name("nothing")
    _FakeSimbad.table = RuntimeError("404 Not Found\nmore detail")
    with pytest.raises(ConnectionError, match="could not be reached: 404"):
        resolve_name("HAT-P-32")


# ── Through the window ──────────────────────────────────────────────────────


@pytest.fixture()
def window(qtbot, monkeypatch):
    pytest.importorskip("pytestqt")
    from astropy.io import fits

    from photon.core.tracking import align_stack
    from photon.ui.main_window import MainWindow

    monkeypatch.setattr(MainWindow, "_check_solver_installation", lambda self: None)
    win = MainWindow()
    qtbot.addWidget(win)
    stack = np.array([_frame(*m, seed=i) for i, m in enumerate(MOTIONS)])
    win.session.image_stack = stack
    win.session.headers = [fits.Header()] * len(stack)
    win.session.alignment = align_stack(stack, fwhm=3.5)
    win._show_frame(0)
    yield win
    logging.getLogger("photon").removeHandler(win._status_handler)


def _wcs() -> WCS:
    wcs = WCS(naxis=2)
    wcs.wcs.crpix = [W / 2, H / 2]
    wcs.wcs.crval = [31.0428, 46.6879]
    wcs.wcs.cdelt = [-5.21 / 3600, 5.21 / 3600]
    wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    return wcs


def test_pixel_entry_selects_the_star(window) -> None:
    x, y = STARS[1]
    window._on_coordinates_submitted("pixel", f"{x + 2:.1f}", f"{y:.1f}", "select_target")
    assert window.session.target_xy == pytest.approx((x, y), abs=0.5)


def test_radec_without_a_solution_says_so(window) -> None:
    window._on_coordinates_submitted("radec", "31.04", "46.69", "select_target")
    assert "Solve Field" in window._coordinate_dialog.message.text()
    assert "plate solution" in window._bottom._status_lbl.toolTip()
    assert window.session.target_xy is None


def test_radec_follows_the_solved_frame_to_the_frame_shown(window) -> None:
    window.session.wcs, window.session.wcs_frame = _wcs(), 0
    sky = window.session.wcs.pixel_to_world(*STARS[1])
    window._show_frame(2)
    window._on_coordinates_submitted(
        "radec", str(sky.ra.deg), str(sky.dec.deg), "select_target"
    )
    assert window.session.reference_frame == 2
    assert window.session.target_xy == pytest.approx(
        tuple(_move(STARS[1:2], *MOTIONS[2])[0]), abs=0.8
    )


def test_empty_sky_and_unreachable_simbad_are_reported(window, qtbot, monkeypatch) -> None:
    window._on_coordinates_submitted("pixel", "15", "15", "select_target")
    assert "No star within" in window._coordinate_dialog.message.text()

    def _fail(name: str) -> None:
        raise ConnectionError("SIMBAD could not be reached: 404")

    monkeypatch.setattr("photon.workers.resolve_worker.resolve_name", _fail)
    window.session.wcs = _wcs()
    window._on_coordinates_submitted("name", "HAT-P-32", "", "select_target")
    qtbot.waitUntil(
        lambda: "could not be reached" in window._coordinate_dialog.message.text(), timeout=3000
    )
    assert window._coordinate_dialog.select_button.isEnabled()
