"""Tests for the geocode cache on disk (aurora.geocoding).  Offline."""

import pickle

import pytest

from aurora import geocoding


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
