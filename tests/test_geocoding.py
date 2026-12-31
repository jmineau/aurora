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


def test_an_address_with_an_unknown_street_is_placed_in_its_town(
    cache_file, monkeypatch
):
    calls = []
    known = {
        "Mason, WI 54856": NS(latitude=46.47, longitude=-91.11, raw={"place_rank": 16}),
        "WI": NS(latitude=44.4, longitude=-89.7, raw={"place_rank": 8}),
        "Bayfield County, WI": NS(
            latitude=46.6, longitude=-91.2, raw={"place_rank": 12}
        ),
    }

    def _search(address):
        calls.append(address)
        return known.get(address)

    monkeypatch.setattr(geocoding, "_geolocator", NS(geocode=_search))
    monkeypatch.setattr(geocoding._nominatim, "min_delay_seconds", 0)
    # The whole address first, then what follows the street line.
    assert geocoding.geocode("12 N Frk Rd, Mason, WI 54856") == (46.47, -91.11)
    assert calls == ["12 N Frk Rd, Mason, WI 54856", "Mason, WI 54856"]
    # Kept under what was typed: the next search asks nobody.
    assert geocoding.geocode("12 N Frk Rd, Mason, WI 54856") == (46.47, -91.11)
    assert len(calls) == 2

    for typed, asked in (
        # Never as far as a state or a county: that is not where they stood.
        ("12 N Frk Rd, WI", 2),
        ("12 N Frk Rd, Bayfield County, WI", 2),
        # A town that is not found is not an address: its state is not asked for.
        ("Masonn, WI", 1),
        ("12 N Frk Rd Mason", 1),
        ("12 N Frk Rd, ", 1),
        ("12 N Frk Rd, Nowhere, WI", 2),
    ):
        del calls[:]
        with pytest.raises(ValueError, match="Could not geocode"):
            geocoding.geocode(typed)
        assert len(calls) == asked, typed
