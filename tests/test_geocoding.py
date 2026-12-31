"""Tests for the place search and its cache on disk (opennight.geocoding).  Offline."""

import pickle
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS

import pytest
from geopy.exc import GeocoderUnavailable

from opennight import geocoding


@pytest.fixture()
def cache_file(tmp_path, monkeypatch):
    path = tmp_path / "geocode_cache.pkl"
    monkeypatch.setattr(geocoding, "_CACHE_FILE", path)
    monkeypatch.setattr(geocoding, "_cache", {})
    return path


def test_saved_places_are_loaded_at_startup(cache_file):
    cache_file.write_bytes(pickle.dumps({"Logan UT": (41.7, -111.8)}))
    geocoding.init_cache()
    assert geocoding.geocode("Logan UT") == (41.7, -111.8)


@pytest.mark.parametrize("keep", [0, -8])
def test_a_damaged_cache_is_ignored_with_a_warning(cache_file, caplog, keep):
    # A power cut during a save leaves an empty file or one that is cut short.
    cache_file.write_bytes(pickle.dumps({"Logan UT": (41.7, -111.8)})[:keep])
    geocoding.init_cache()
    assert geocoding._cache == {}
    assert "geocode_cache.pkl" in caplog.text


def test_searches_at_once_reach_nominatim_one_by_one_with_a_gap(
    cache_file, monkeypatch
):
    calls = []

    def _search(address):
        calls.append((address, time.monotonic()))
        return NS(latitude=41.7, longitude=-111.8)

    def _reverse(point, **kwargs):
        calls.append(("reverse", time.monotonic()))

    monkeypatch.setattr(geocoding, "_geolocator", NS(geocode=_search, reverse=_reverse))
    monkeypatch.setattr(geocoding._nominatim, "min_delay_seconds", 0.1)
    names = ["Logan", "Preston", "Snowville", "Logan"]
    with ThreadPoolExecutor(len(names)) as pool:
        assert set(pool.map(geocoding.geocode, names)) == {(41.7, -111.8)}
    # A reverse lookup takes its turn too.
    assert geocoding.reverse_place(41.7, -111.8) is None

    *searches, last = [name for name, _ in calls]
    assert sorted(searches) == ["Logan", "Preston", "Snowville"] and last == "reverse"
    times = [when for _, when in calls]
    assert all(b - a > 0.09 for a, b in zip(times, times[1:], strict=False))
    assert set(pickle.loads(cache_file.read_bytes())) == set(names)

    # Neither a known name nor coordinates wait for a turn.
    monkeypatch.setattr(geocoding._nominatim, "min_delay_seconds", 3600)
    assert geocoding.geocode("Logan") == (41.7, -111.8)
    assert geocoding.geocode("64.2,-21.9") == (64.2, -21.9)


def test_a_failed_search_raises_and_is_not_repeated(cache_file, monkeypatch):
    calls = []

    def _down(address):
        calls.append(address)
        raise GeocoderUnavailable("down")

    monkeypatch.setattr(geocoding, "_geolocator", NS(geocode=_down))
    with pytest.raises(GeocoderUnavailable):
        geocoding.geocode("Logan")
    assert calls == ["Logan"]


# From test_data/decoding.csv of github.com/google/open-location-code:
# code, then the south, west, north and east edges of its cell.
@pytest.mark.parametrize(
    ("code", "south", "west", "north", "east"),
    [
        ("7FG49QCJ+2V", 20.37, 2.782125, 20.370125, 2.78225),
        ("7FG49QCJ+2VX", 20.3701, 2.78221875, 20.370125, 2.78225),
        ("4VCPPQGP+Q9", -41.273125, 174.785875, -41.273, 174.786),
        ("22222222+22", -90.0, -180.0, -89.999875, -179.999875),
        ("CFX3X2X2+X2", 89.999875, 1, 90, 1.000125),
        ("96QQM963+G8J", 65.661325, -84.64675, 65.66135, -84.64671875),
        ("3JW85H3C+77W", -51.846775, 66.5706875, -51.84675, 66.57071875),
    ],
)
def test_a_plus_code_is_the_middle_of_its_cell(code, south, west, north, east):
    middle = pytest.approx(((south + north) / 2, (west + east) / 2), abs=1e-9)
    # As Google Maps writes it, in small letters, and with a town it does not need.
    for typed in (code, f" {code.lower()} ", f"{code} Nowhere, at all"):
        assert geocoding.geocode(typed) == middle


# From test_data/shortCodeTests.csv there: the full code, a place nearby, the short code.
@pytest.mark.parametrize(
    ("full", "lat", "lon", "short"),
    [
        ("9C3W9QCJ+2VX", 51.3708675, -1.217765625, "CJ+2VX"),
        # The same short code from a town in each of the areas around it.
        ("9C3W9QCJ+2VX", 51.3852125, -1.217765625, "9QCJ+2VX"),
        ("9C3W9QCJ+2VX", 51.3701125, -1.202665625, "9QCJ+2VX"),
        ("9C3W9QCJ+2VX", 51.3550125, -1.217765625, "9QCJ+2VX"),
        ("8FVC2GGG+GG", 46.976, 8.526, "2GGG+GG"),
        ("8FRCXGGG+GG", 47.026, 8.526, "XGGG+GG"),
        ("8FR9GXGG+GG", 46.526, 8.026, "GXGG+GG"),
        ("8FRCG2GG+GG", 46.526, 7.976, "G2GG+GG"),
        # Next to a pole there is no area beyond it.
        ("CFX22222+22", 89.6, 0.0, "2222+22"),
        ("2CXXXXXX+XX", -81.0, 0.0, "XXXXXX+XX"),
        # A town across the 180 degree line from its spot (not a row of that file).
        ("5VMX4XXH+XX", -16.80, -179.95, "4XXH+XX"),
        ("5VMX4XXH+XX", -16.80, 180.0, "4XXH+XX"),
    ],
)
def test_a_short_plus_code_is_the_one_nearest_its_town(
    cache_file, monkeypatch, full, lat, lon, short
):
    calls = []

    def _search(address):
        calls.append(address)
        return NS(latitude=lat, longitude=lon)

    monkeypatch.setattr(geocoding, "_geolocator", NS(geocode=_search))
    monkeypatch.setattr(geocoding._nominatim, "min_delay_seconds", 0)
    there = pytest.approx(geocoding.geocode(full), abs=1e-9)
    assert geocoding.geocode(f"{short} Mason, Wisconsin") == there
    assert geocoding.geocode(f"{short.lower()},Mason, Wisconsin") == there
    # Only the town is looked up, once, and no code is kept on disk.
    assert calls == ["Mason, Wisconsin"]
    assert set(geocoding._cache) == {"Mason, Wisconsin"}


def test_what_is_not_a_plus_code(cache_file, monkeypatch):
    calls = []
    monkeypatch.setattr(geocoding, "_geolocator", NS(geocode=calls.append))
    monkeypatch.setattr(geocoding._nominatim, "min_delay_seconds", 0)
    # A short code alone could be anywhere, and these two are off the globe.
    for typed in ("9QCJ+2V", "F2222222+22", "2X222222+22"):
        with pytest.raises(geocoding.PlusCodeError, match="plus code"):
            geocoding.geocode(typed)
    assert calls == []
    # Coordinates and a full code are read here; anything else may be searched for.
    assert [
        geocoding.needs_search(t)
        for t in ("41.9,-112.7", "85H9W7CR+22", "85h9w7cr+22 x", "W7CR+22 Snowville")
    ] == [False, False, False, True]
    # An odd number of digits, one that no code has, and a name with a plus in it.
    for typed in ("9QC+2V Mason", "9QCA+2V Mason", "Bed + Breakfast, Mason"):
        with pytest.raises(ValueError, match="Could not geocode"):
            geocoding.geocode(typed)
    assert calls == ["9QC+2V Mason", "9QCA+2V Mason", "Bed + Breakfast, Mason"]
