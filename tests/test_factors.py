"""
Unit tests for individual factor conversion functions.

Only pure / local calculations are tested here (darkness gate, moon phase,
terrain geometry).  Network-dependent factor functions are covered by
testing the scoring model inputs in test_score.py.
"""

import datetime as dt
import math

import pytest

from aurora.factors import kp as kp_module
from aurora.factors import ovation
from aurora.factors.kp import _parse_latest_kp
from aurora.factors.moon import fetch_moon
from aurora.factors.terrain import _offset_point
from aurora.factors.weather import (
    _ARCHIVE_URL,
    _DEFAULT_PWV_MM,
    _PWV_VAR,
    _URL,
    _combine,
    _extract_pwv,
    fetch_weather,
    fetch_weather_archive,
)
from aurora.score import _darkness

# ── SWPC Kp parsing (regression: feed is dicts, not lists) ────────────────────


class TestKpParsing:
    def test_prefers_estimated_kp(self):
        data = [
            {"time_tag": "t1", "kp_index": 2, "estimated_kp": 1.67, "kp": "2M"},
            {"time_tag": "t2", "kp_index": 3, "estimated_kp": 3.33, "kp": "3Z"},
        ]
        assert _parse_latest_kp(data) == pytest.approx(2.5)

    def test_noisy_minutes_are_averaged(self):
        noisy = [{"estimated_kp": v} for v in [0.0, 1.33] * 15]
        assert _parse_latest_kp(noisy) == pytest.approx(0.67, abs=0.05)

    def test_only_the_newest_quarter_hour_counts(self):
        data = [{"estimated_kp": 8.0}] * 60 + [{"estimated_kp": 2.0}] * 15
        assert _parse_latest_kp(data) == pytest.approx(2.0)

    def test_falls_back_to_kp_index(self):
        assert _parse_latest_kp([{"time_tag": "t", "kp_index": 4}]) == pytest.approx(
            4.0
        )

    def test_skips_trailing_nulls(self):
        data = [
            {"estimated_kp": 5.0},
            {"estimated_kp": None, "kp_index": None},
        ]
        assert _parse_latest_kp(data) == pytest.approx(5.0)

    def test_empty_is_zero(self):
        assert _parse_latest_kp([]) == 0.0


# ── Weather PWV extraction (regression: missing series must not IndexError) ────


class TestPwvExtraction:
    def test_missing_series_uses_default(self):
        assert _extract_pwv({"cloud_cover": [0, 0]}, idx=1) == _DEFAULT_PWV_MM

    def test_short_series_uses_default(self):
        # idx beyond the (absent) PWV series must not raise.
        assert (
            _extract_pwv({"total_column_integrated_water_vapour": [None]}, idx=5)
            == _DEFAULT_PWV_MM
        )

    def test_present_value_used(self):
        h = {"total_column_integrated_water_vapour": [10.0, 12.5, 15.0]}
        assert _extract_pwv(h, idx=1) == pytest.approx(12.5)


# ── Moon tests ────────────────────────────────────────────────────────────────


class TestMoon:
    def test_new_moon_illumination_near_zero(self):
        """Known new moon – illumination should be close to 0."""
        # 2025-01-29 was a new moon
        when = dt.datetime(2025, 1, 29, 12, 0, tzinfo=dt.UTC)
        result = fetch_moon(when)
        assert result.illumination < 0.15

    def test_full_moon_illumination_near_one(self):
        """Known full moon – illumination should be close to 1."""
        # 2025-02-12 was a full moon
        when = dt.datetime(2025, 2, 12, 12, 0, tzinfo=dt.UTC)
        result = fetch_moon(when)
        assert result.illumination > 0.85

    def test_illumination_bounded(self):
        """Illumination must always be in [0, 1]."""
        for month in range(1, 13):
            when = dt.datetime(2025, month, 15, 0, 0, tzinfo=dt.UTC)
            result = fetch_moon(when)
            assert 0.0 <= result.illumination <= 1.0

    def test_phase_days_bounded(self):
        """Phase days must be in [0, 29.53)."""
        when = dt.datetime(2025, 6, 15, 0, 0, tzinfo=dt.UTC)
        result = fetch_moon(when)
        assert 0.0 <= result.phase_days < 29.53

    def test_without_location_effective_equals_illumination(self):
        """No lat/lon -> altitude gate skipped, effective == illuminated fraction."""
        when = dt.datetime(2025, 2, 12, 12, 0, tzinfo=dt.UTC)  # full moon
        r = fetch_moon(when)
        assert r.altitude_deg is None
        assert r.effective_illumination == r.illumination

    def test_moon_below_horizon_has_no_effect(self):
        """
        The July 3 2026 Utah case: bright moon but below the horizon at 11pm MDT.

        05:00 UTC Jul 4 = 23:00 MDT at 41.68N,-112.71 — moon elevation ~ -5.6°.
        """
        when = dt.datetime(2026, 7, 4, 5, 0, tzinfo=dt.UTC)
        r = fetch_moon(when, 41.680567, -112.707793)
        assert r.illumination > 0.8  # bright (waning gibbous)
        assert r.altitude_deg < 0  # but below the horizon
        assert r.effective_illumination == pytest.approx(0.0)  # so no effect

    def test_moon_above_horizon_contributes(self):
        """Two hours later the same moon has risen and does contribute."""
        when = dt.datetime(2026, 7, 4, 8, 0, tzinfo=dt.UTC)  # ~02:00 MDT
        r = fetch_moon(when, 41.680567, -112.707793)
        assert r.altitude_deg > 0
        assert r.effective_illumination > 0.0


# ── Terrain geometry tests ────────────────────────────────────────────────────


class TestTerrainGeometry:
    def test_offset_point_north(self):
        """A northward offset should increase latitude and leave longitude unchanged."""
        new_lat, new_lon = _offset_point(50.0, 10.0, bearing_deg=0.0, distance_m=10_000)
        assert new_lat > 50.0
        assert abs(new_lon - 10.0) < 0.01

    def test_offset_point_east(self):
        """An eastward offset should increase longitude and leave latitude unchanged."""
        new_lat, new_lon = _offset_point(
            50.0, 10.0, bearing_deg=90.0, distance_m=10_000
        )
        assert new_lon > 10.0
        assert abs(new_lat - 50.0) < 0.01

    def test_offset_distance_is_consistent(self):
        """The returned point should be approximately *distance_m* from the origin."""
        lat, lon = 45.0, -93.0
        new_lat, new_lon = _offset_point(lat, lon, bearing_deg=45.0, distance_m=20_000)
        R = 6_371_000.0
        dlat = math.radians(new_lat - lat) * R
        dlon = math.radians(new_lon - lon) * R * math.cos(math.radians(lat))
        computed = math.sqrt(dlat**2 + dlon**2)
        assert abs(computed - 20_000) < 500  # within 500 m


# ── Darkness gate tests (extended) ───────────────────────────────────────────


class TestDarknessExtended:
    def test_arctic_summer_midnight_is_bright(self):
        """At 75°N in June, even midnight may not reach astronomical darkness."""
        when = dt.datetime(2025, 6, 21, 0, 0, tzinfo=dt.UTC)
        d = _darkness(75.0, 0.0, when)
        # Midnight sun: darkness should be 0 or very low
        assert d < 0.3

    def test_southern_hemisphere_summer(self):
        """December midnight at 70°S is southern summer – sun barely sets."""
        when = dt.datetime(2025, 12, 21, 0, 0, tzinfo=dt.UTC)
        d = _darkness(-70.0, 0.0, when)
        assert d < 0.3

    def test_equatorial_darkness(self):
        """At the equator the sun sets quickly; midnight should be fully dark."""
        when = dt.datetime(2025, 3, 21, 0, 0, tzinfo=dt.UTC)
        d = _darkness(0.0, 0.0, when)
        assert d == 1.0


# ── Weather: cloud layers at both sample points ───────────────────────────────


def _loc(total, low, mid, high):
    return {
        "hourly": {
            "time": ["2026-07-04T05:00", "2026-07-04T06:00"],
            "cloud_cover": [0, total],
            "cloud_cover_low": [0, low],
            "cloud_cover_mid": [0, mid],
            "cloud_cover_high": [0, high],
        }
    }


class TestWeatherLayers:
    WHEN = dt.datetime(2026, 7, 4, 6, 30, tzinfo=dt.UTC)

    def test_two_points_keep_their_own_layers(self):
        w = _combine([_loc(80, 0, 0, 80), _loc(100, 100, 0, 20)], self.WHEN)
        assert w.overhead_layers == (0.0, 0.0, 80.0, 80.0)
        assert w.poleward_layers == (100.0, 0.0, 20.0, 100.0)

    def test_single_point_reuses_overhead(self):
        w = _combine(_loc(60, 60, 0, 0), self.WHEN)
        assert w.poleward_layers == w.overhead_layers

    def test_missing_poleward_layers_fall_back_to_total(self):
        from aurora.factors.weather import WeatherResult
        from aurora.score import sightline_cloud_cover

        w = WeatherResult(0, 0, 0, 0, 10.0, cloud_cover_poleward=40.0)
        assert sightline_cloud_cover(w.overhead_layers, w.poleward_layers, 0.0) == 40.0


# ── Weather: real PWV from forecast and archive (mock transport, no network) ──


def _weather_payload(pwv, hour="2026-07-04T06:00"):
    def loc():
        h = {
            "time": [hour],
            "cloud_cover": [10],
            "cloud_cover_low": [0],
            "cloud_cover_mid": [0],
            "cloud_cover_high": [10],
        }
        if pwv is not None:
            h[_PWV_VAR] = [pwv]
        return {"hourly": h}

    return [loc(), loc()]


def _fetch(coro_factory, pwv):
    import asyncio

    import httpx

    seen = {}

    def handler(request):
        seen["url"] = str(request.url).split("?")[0]
        seen["hourly"] = request.url.params["hourly"]
        seen["latitude"] = request.url.params["latitude"]
        return httpx.Response(200, json=_weather_payload(pwv))

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await coro_factory(client)

    return asyncio.run(go()), seen


class TestRealPwv:
    WHEN = dt.datetime(2026, 7, 4, 6, 0)

    def test_forecast_requests_and_uses_pwv(self):
        w, seen = _fetch(lambda c: fetch_weather(c, 41.68, -112.71), 7.5)
        assert seen["url"] == _URL
        assert _PWV_VAR in seen["hourly"].split(",")
        assert "," in seen["latitude"]  # overhead + poleward point
        assert w.pwv_mm == 7.5

    def test_archive_requests_and_uses_the_same_field(self):
        w, seen = _fetch(
            lambda c: fetch_weather_archive(c, 41.68, -112.71, self.WHEN), 15.1
        )
        assert seen["url"] == _ARCHIVE_URL
        assert _PWV_VAR in seen["hourly"].split(",")
        assert w.pwv_mm == 15.1

    def test_missing_or_null_series_falls_back(self):
        w, _ = _fetch(
            lambda c: fetch_weather_archive(c, 41.68, -112.71, self.WHEN), None
        )
        assert w.pwv_mm == _DEFAULT_PWV_MM
        assert _extract_pwv({_PWV_VAR: [None]}, 0) == _DEFAULT_PWV_MM

    def test_dry_air_scores_above_the_old_constant(self):
        from aurora.score import f_pwv

        assert f_pwv(5.0) > f_pwv(_DEFAULT_PWV_MM) > f_pwv(35.0)


# ── OVATION grid across the Greenwich meridian (issue 11) ─────────────────────


def _ovation_payload(prob_at_lon):
    """An SWPC-shaped OVATION feed whose probability depends only on longitude."""
    return {
        "Observation Time": "2026-12-19T06:00:00Z",
        "Forecast Time": "2026-12-19T06:30:00Z",
        "coordinates": [
            [lon, lat, prob_at_lon(lon)] for lon in range(360) for lat in range(-90, 91)
        ],
    }


async def _fetch_ovation(monkeypatch, payload, lat, lon):
    import httpx

    monkeypatch.setattr(ovation, "_cache", None)
    monkeypatch.setattr(ovation, "_retry_at", None)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    async with httpx.AsyncClient(transport=transport) as client:
        return await ovation.fetch_ovation(client, lat, lon)


class TestOvationGreenwich:
    """The grid has columns at 0..359 °E; 359..360 must wrap back to column 0."""

    async def test_london_is_not_zero(self, monkeypatch):
        # London (-0.13 °E -> 359.87) sits between the last column and the first.
        result = await _fetch_ovation(
            monkeypatch, _ovation_payload(lambda lon: 50.0), 51.51, -0.13
        )
        assert result.probability == pytest.approx(50.0)
        assert all(p == pytest.approx(50.0) for _, p in result.poleward_profile)

    async def test_interpolates_between_359_and_0(self, monkeypatch):
        # Halfway between the 359 °E column (20 %) and the 0 °E column (60 %).
        payload = _ovation_payload(lambda lon: 60.0 if lon == 0 else 20.0)
        result = await _fetch_ovation(monkeypatch, payload, 51.0, -0.5)
        assert result.probability == pytest.approx(40.0)


# ── A failed NOAA refresh falls back to the last good value (issue 25) ────────


def _failing(requests, response):
    """A MockTransport that counts requests and always answers *response* (status, body)."""
    import httpx

    status, body = response

    def handler(request):
        requests.append(request)
        return httpx.Response(status, content=body)

    return httpx.MockTransport(handler)


def _age_cache(module, minutes):
    """Pretend the cached value was fetched *minutes* ago (fetched_at is last)."""
    *value, _ = module._cache
    then = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=minutes)
    module._cache = (*value, then)


_TRUNCATED = (200, b'{"Observation Time": "2026-12-18T17:00:00Z", "coord')


class TestOvationStaleFallback:
    @pytest.mark.parametrize("response", [(500, b""), _TRUNCATED])
    async def test_failed_refresh_uses_the_last_grid(self, monkeypatch, response):
        import httpx

        await _fetch_ovation(monkeypatch, _ovation_payload(lambda lon: 30.0), 45, -100)
        _age_cache(ovation, 20)  # past the 15 min TTL
        requests = []
        async with httpx.AsyncClient(transport=_failing(requests, response)) as client:
            result = await ovation.fetch_ovation(client, 45, -100)
            # Reach asks for ~100 sites a cycle: no new request until the retry time.
            again = await ovation.fetch_ovation(client, 46, -100)
        assert result.probability == pytest.approx(30.0)
        assert again.probability == pytest.approx(30.0)
        assert len(requests) == 1

    async def test_too_old_a_grid_is_not_used(self, monkeypatch):
        import httpx

        await _fetch_ovation(monkeypatch, _ovation_payload(lambda lon: 30.0), 45, -100)
        _age_cache(ovation, 61)
        async with httpx.AsyncClient(transport=_failing([], (500, b""))) as client:
            with pytest.raises(RuntimeError, match="No OVATION grid"):
                await ovation.fetch_ovation(client, 45, -100)

    async def test_no_grid_yet_raises_the_error(self, monkeypatch):
        import httpx

        monkeypatch.setattr(ovation, "_cache", None)
        monkeypatch.setattr(ovation, "_retry_at", None)
        async with httpx.AsyncClient(transport=_failing([], (500, b""))) as client:
            with pytest.raises(httpx.HTTPStatusError):
                await ovation.fetch_ovation(client, 45, -100)


class TestKpStaleFallback:
    @pytest.fixture()
    def cached_kp(self, monkeypatch):
        """A Kp of 4.33 in the cache, as if fetched 10 min ago."""
        then = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10)
        monkeypatch.setattr(kp_module, "_cache", (4.33, then))

    @pytest.mark.parametrize("response", [(503, b""), (200, b'[{"time_tag": "2026-')])
    async def test_failed_refresh_uses_the_last_value(self, cached_kp, response):
        import httpx

        async with httpx.AsyncClient(transport=_failing([], response)) as client:
            result = await kp_module.fetch_kp(client)
        assert result.kp_index == pytest.approx(4.33)

    async def test_too_old_a_value_is_not_used(self, cached_kp):
        import httpx

        _age_cache(kp_module, 31)
        async with httpx.AsyncClient(transport=_failing([], (503, b""))) as client:
            with pytest.raises(httpx.HTTPStatusError):
                await kp_module.fetch_kp(client)
