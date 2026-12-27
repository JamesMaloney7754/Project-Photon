"""Observation time parsing: offsets, mid-exposure and failure messages."""

from __future__ import annotations

import pytest
from astropy.io import fits
from astropy.time import Time

from photon.core.fits_loader import parse_date_obs, read_observation_times


def _headers(cards: list[dict]) -> list[fits.Header]:
    return [fits.Header(c) for c in cards]


@pytest.mark.parametrize(
    "text",
    [
        "2017-12-19T18:33:43.317-0700",
        "2017-12-19T18:33:43.317-07:00",
        "2017-12-20T01:33:43.317Z",
        "2017-12-20T01:33:43.317",
        "2017-12-20T07:03:43.317+0530",
    ],
)
def test_parse_date_obs_converts_to_utc(text: str) -> None:
    assert parse_date_obs(text).isoformat() == "2017-12-20T01:33:43.317000"


def test_date_only_uses_time_obs() -> None:
    assert parse_date_obs("2017-12-20", "01:33:43").isoformat() == "2017-12-20T01:33:43"


def test_date_without_time_is_rejected() -> None:
    with pytest.raises(ValueError, match="no time of day"):
        parse_date_obs("2017-12-20")


def test_times_are_mid_exposure() -> None:
    info = read_observation_times(
        _headers([{"DATE-OBS": "2017-12-19T18:00:00-0700", "EXPTIME": 120.0}])
    )
    assert info.times[0].isot == "2017-12-20T01:01:00.000"
    assert info.warnings == []


@pytest.mark.parametrize("keyword,value", [("JD", 2458107.5), ("MJD", 58107.0)])
def test_jd_and_mjd_still_work(keyword: str, value: float) -> None:
    info = read_observation_times(_headers([{keyword: value, "EXPTIME": 60.0}]))
    expected = Time(value, format=keyword.lower(), scale="utc").unix + 30.0
    assert info.times[0].unix == pytest.approx(expected, abs=1e-3)


def test_missing_exposure_is_reported() -> None:
    info = read_observation_times(_headers([{"DATE-OBS": "2017-12-20T01:00:00"}]))
    assert info.times[0].isot == "2017-12-20T01:00:00.000"
    assert "EXPTIME" in info.warnings[0]


def test_unreadable_time_names_the_frame() -> None:
    headers = _headers([{"DATE-OBS": "2017-12-20T01:00:00"}, {"DATE-OBS": "yesterday"}])
    with pytest.raises(ValueError, match="frame 2"):
        read_observation_times(headers)
