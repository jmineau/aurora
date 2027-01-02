"""
Unit tests for individual factor conversion functions.

Only pure / local calculations are tested here (darkness gate, moon phase,
terrain geometry).  Network-dependent factor functions are covered by
testing the scoring model inputs in test_score.py.
"""

import asyncio
import datetime as dt

import httpx
import numpy as np
import pytest

from opennight.factors import kp as kp_module
from opennight.factors import kp_outlook, ovation, solar_wind
from opennight.factors.kp import _parse_latest_kp, _select_kp
from opennight.factors.moon import fetch_moon
from opennight.factors.weather import (
    _ARCHIVE_URL,
    _DEFAULT_PWV_MM,
    _PWV_VAR,
    _URL,
    _combine,
    _extract_pwv,
    fetch_weather,
    fetch_weather_archive,
)
from opennight.score import _darkness

# ── SWPC Kp parsing (regression: feed is dicts, not lists) ────────────────────


def _kp_feed(*entries):
    """An SWPC-shaped Kp feed: one entry a minute, the newest at 07:30 UTC."""
    newest = dt.datetime(2026, 12, 28, 7, 30)
    n = len(entries)
    return [
        {"time_tag": (newest - dt.timedelta(minutes=n - 1 - i)).isoformat()} | entry
        for i, entry in enumerate(entries)
    ]


def _mean_kp(*entries):
    return _parse_latest_kp(_kp_feed(*entries))[0]


class TestKpParsing:
    def test_prefers_estimated_kp(self):
        data = [
            {"kp_index": 2, "estimated_kp": 1.67, "kp": "2M"},
            {"kp_index": 3, "estimated_kp": 3.33, "kp": "3Z"},
        ]
        assert _mean_kp(*data) == pytest.approx(2.5)

    def test_noisy_minutes_are_averaged(self):
        noisy = [{"estimated_kp": v} for v in [0.0, 1.33] * 15]
        assert _mean_kp(*noisy) == pytest.approx(0.67, abs=0.05)

    def test_only_the_newest_quarter_hour_counts(self):
        data = [{"estimated_kp": 8.0}] * 60 + [{"estimated_kp": 2.0}] * 15
        assert _mean_kp(*data) == pytest.approx(2.0)

    def test_falls_back_to_kp_index(self):
        assert _mean_kp({"kp_index": 4}) == pytest.approx(4.0)

    def test_a_null_estimate_falls_back_to_kp_index(self):
        assert _mean_kp({"estimated_kp": None, "kp_index": 6}) == 6.0

    def test_skips_trailing_nulls(self):
        data = [
            {"estimated_kp": 5.0},
            {"estimated_kp": None, "kp_index": None},
        ]
        kp, newest = _parse_latest_kp(_kp_feed(*data))
        assert kp == pytest.approx(5.0)
        # The time of the newest value, not of the empty entry after it.
        assert newest == dt.datetime(2026, 12, 28, 7, 29, tzinfo=dt.UTC)

    # The estimate belongs to a 3-hour block of UTC and starts over with each.
    def test_a_new_block_does_not_read_as_calm(self):
        # 04:31 to 06:03 UTC, as on 2026-12-30: 3.33 until 05:59, then from zero.
        feed = _kp_feed(*[{"estimated_kp": 3.33}] * 89, *[{"estimated_kp": 0.33}] * 4)
        for entry, minute in zip(feed, range(93), strict=True):
            entry["time_tag"] = (
                dt.datetime(2026, 12, 30, 4, 31) + dt.timedelta(minutes=minute)
            ).isoformat()
        assert _parse_latest_kp(feed)[0] == pytest.approx(3.33)

    def test_a_storm_that_starts_counts_at_once(self):
        quiet, storm = [{"estimated_kp": 1.0}] * 100, [{"estimated_kp": 6.0}] * 15
        assert _mean_kp(*quiet, *storm) == pytest.approx(6.0)

    def test_only_the_block_before_counts(self):
        # A storm that ended more than one block ago: 04:00 and 07:30 UTC.
        feed = _kp_feed({"estimated_kp": 8.0}, {"estimated_kp": 2.0})
        feed[0]["time_tag"] = "2026-12-28T04:00:00"
        assert _parse_latest_kp(feed)[0] == pytest.approx(8.0)
        feed[0]["time_tag"] = "2026-12-28T02:59:00"
        assert _parse_latest_kp(feed)[0] == pytest.approx(2.0)

    @pytest.mark.parametrize("data", [[], [{"time_tag": "t", "estimated_kp": None}]])
    def test_a_feed_without_a_value_is_an_error_not_quiet(self, data):
        with pytest.raises(ValueError, match="no Kp"):
            _parse_latest_kp(data)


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

    @pytest.mark.parametrize("day", [11, 25])
    def test_a_quarter_moon_is_half_lit(self, day):
        """Last quarter was 2026-03-11, first quarter 2026-03-25."""
        when = dt.datetime(2026, 3, day, 12, 0, tzinfo=dt.UTC)
        assert fetch_moon(when).illumination == pytest.approx(0.5, abs=0.05)

    def test_phase_days_bounded(self):
        """The phase must be on astral's scale, [0, 28)."""
        when = dt.datetime(2025, 6, 15, 0, 0, tzinfo=dt.UTC)
        result = fetch_moon(when)
        assert 0.0 <= result.phase_days < 28.0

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

    def test_null_cover_is_overcast_not_clear(self):
        from opennight.score import sightline_cloud_cover

        gap = _loc(None, None, None, None)
        w = _combine([gap, gap], self.WHEN)
        assert sightline_cloud_cover(
            w.overhead_layers, w.poleward_layers, 10.0
        ) == pytest.approx(100.0, abs=0.1)
        # A known total still caps layers that are missing.
        w = _combine(_loc(0, None, None, None), self.WHEN)
        assert sightline_cloud_cover(w.overhead_layers, w.poleward_layers, 10.0) == 0.0

    @pytest.mark.parametrize("gap", [(None,) * 4, (100, None, 0, 100)])
    def test_archive_refuses_an_hour_without_cloud(self, gap):
        import asyncio

        import httpx

        locs = [_loc(20, 20, 0, 0), _loc(*gap)]
        transport = httpx.MockTransport(lambda r: httpx.Response(200, json=locs))

        async def go():
            async with httpx.AsyncClient(transport=transport) as client:
                await fetch_weather_archive(client, 41.68, -112.71, self.WHEN)

        with pytest.raises(ValueError, match="no archived cloud"):
            asyncio.run(go())

    def test_missing_poleward_layers_fall_back_to_total(self):
        from opennight.factors.weather import WeatherResult
        from opennight.score import sightline_cloud_cover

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
        from opennight.score import f_pwv

        assert f_pwv(5.0) > f_pwv(_DEFAULT_PWV_MM) > f_pwv(35.0)


# ── OVATION grid across the Greenwich meridian (issue 11) ─────────────────────


def _ovation_payload(prob_at_lon, minutes_old=5):
    """An SWPC-shaped OVATION feed whose probability depends only on longitude."""
    observed = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=minutes_old)
    forecast = observed + dt.timedelta(minutes=65)
    return {
        "Observation Time": observed.strftime("%Y-%m-%dT%H:%M:00Z"),
        "Forecast Time": forecast.strftime("%Y-%m-%dT%H:%M:00Z"),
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
_NO_CELLS = (200, b'{"coordinates": []}')
_NO_TIME = (200, b'{"coordinates": [[0, 0, 1]], "Observation Time": null}')


class TestOvationStaleFallback:
    @pytest.mark.parametrize(
        "response",
        [(500, b""), _TRUNCATED, _NO_CELLS, _NO_TIME, (200, b"null"), (200, b"[]")],
    )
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

    async def test_a_feed_that_stopped_updating_is_an_error(self, monkeypatch):
        """NOAA answers 200 with the same old file: not current conditions."""
        frozen = _ovation_payload(lambda lon: 80.0, minutes_old=12 * 60)
        with pytest.raises(ValueError, match="OVATION feed stopped"):
            await _fetch_ovation(monkeypatch, frozen, 45, -100)

    async def test_a_held_grid_ages_by_its_own_time(self, monkeypatch):
        """Fetched while just good enough, it is not held for another hour."""
        import httpx

        old = _ovation_payload(lambda lon: 80.0, minutes_old=65 + 55)
        await _fetch_ovation(monkeypatch, old, 45, -100)
        interp, observed, forecast, fetched = ovation._cache
        shift = dt.timedelta(minutes=20)  # past the 15 min TTL
        monkeypatch.setattr(
            ovation,
            "_cache",
            (interp, observed - shift, forecast - shift, fetched - shift),
        )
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
        """A Kp of 4.33 in the cache, as if fetched 10 min ago, then 4 min old."""
        then = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10)
        newest = then - dt.timedelta(minutes=4)
        monkeypatch.setattr(kp_module, "_cache", (4.33, newest, then))
        monkeypatch.setattr(kp_module, "_retry_at", None)

    @pytest.mark.parametrize(
        "response",
        [
            (503, b""),
            (200, b'[{"time_tag": "2026-'),
            (200, b"[]"),
            (200, b"null"),
            (200, b'{"error": 1}'),
        ],
    )
    async def test_failed_refresh_uses_the_last_value(
        self, monkeypatch, cached_kp, response
    ):
        import httpx

        requests = []
        async with httpx.AsyncClient(transport=_failing(requests, response)) as client:
            for _ in range(10):  # every check of a cycle asks
                result = await kp_module.fetch_kp(client)
                assert result.kp_index == pytest.approx(4.33)
            assert len(requests) == 1
            monkeypatch.setattr(kp_module, "_retry_at", dt.datetime.now(dt.UTC))
            await kp_module.fetch_kp(client)
        assert len(requests) == 2  # the minute is over

    async def test_too_old_a_value_is_not_used(self, monkeypatch, cached_kp):
        import httpx

        # Downloaded 10 minutes ago, but its newest estimate is 31 minutes old:
        # the limit counts from the data's own time.
        now = dt.datetime.now(dt.UTC)
        monkeypatch.setattr(
            kp_module,
            "_cache",
            (4.33, now - dt.timedelta(minutes=31), now - dt.timedelta(minutes=10)),
        )
        requests = []
        failing = _failing(requests, (503, b""))
        async with httpx.AsyncClient(transport=failing) as client:
            for _ in range(2):
                with pytest.raises(RuntimeError, match="No Kp younger"):
                    await kp_module.fetch_kp(client)
        assert len(requests) == 1

    @pytest.mark.parametrize(("minutes_old", "current"), [(4, True), (11 * 60, False)])
    async def test_a_feed_that_stopped_updating_is_an_error(
        self, monkeypatch, minutes_old, current
    ):
        """NOAA answers 200 with the same old file: not current conditions."""
        import httpx

        monkeypatch.setattr(kp_module, "_cache", None)
        monkeypatch.setattr(kp_module, "_retry_at", None)
        newest = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=minutes_old)
        feed = [{"time_tag": newest.strftime("%Y-%m-%dT%H:%M:00"), "estimated_kp": 7.0}]
        transport = httpx.MockTransport(lambda r: httpx.Response(200, json=feed))
        async with httpx.AsyncClient(transport=transport) as client:
            if current:
                assert (await kp_module.fetch_kp(client)).kp_index == 7.0
            else:
                with pytest.raises(ValueError, match="Kp feed stopped"):
                    await kp_module.fetch_kp(client)


def _wind_row(stamp, active=True, bz=-4.0, speed=500.0, density=3.0):
    return {
        "time_tag": stamp,
        "active": active,
        "bz_gsm": bz,
        "proton_speed": speed,
        "proton_density": density,
    }


def _watch(serial, issued, days, cancels=None):
    """An entry of SWPC's alerts.json, cut to what is read."""
    return {
        "issue_datetime": issued,
        "message": "Space Weather Message Code: WATA20\r\n"
        f"Serial Number: {serial}\r\n\r\n"
        f"{'CANCEL ' if cancels else ''}WATCH: Geomagnetic Storm Category G1 Predicted\r\n"
        + (f"Cancel Serial Number: {cancels}\r\n" if cancels else "")
        + f"Highest Storm Level Predicted by Day:\r\n{days}\r\n",
    }


def _feed(name):
    """A NOAA feed: its module, lock, cache, fetch and a good answer."""
    stamp = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:00")
    days = ":Issued: 2026 Dec 28 0230 UTC\n2026 Dec 28     105           5          2\n"
    return {
        "ovation": (
            ovation,
            "_lock",
            "_cache",
            lambda client: ovation.fetch_ovation(client, 45, -100),
            {"json": _ovation_payload(lambda lon: 10.0)},
        ),
        "kp": (
            kp_module,
            "_lock",
            "_cache",
            kp_module.fetch_kp,
            {"json": [{"time_tag": stamp, "estimated_kp": 3.0}]},
        ),
        "outlook": (
            kp_outlook,
            "_lock",
            "_cache",
            kp_outlook.fetch_kp_outlook,
            {"json": [{"time_tag": stamp, "kp": 3.0, "observed": "observed"}]},
        ),
        "days": (
            kp_outlook,
            "_days_lock",
            "_days_cache",
            kp_outlook.fetch_kp_days,
            {"text": days},
        ),
        "wind": (
            solar_wind,
            "_lock",
            "_cache",
            solar_wind.fetch_solar_wind,
            # One answer for its three files: rows of both tables, and no power.
            {"json": [_wind_row(stamp)]},
        ),
        "watch": (
            solar_wind,
            "_watch_lock",
            "_watch_cache",
            solar_wind.fetch_storm_watch,
            {"json": [_watch(1149, stamp, "Dec 31:  G1 (Minor)")]},
        ),
    }[name]


@pytest.mark.parametrize("name", ["ovation", "kp", "outlook", "days", "wind", "watch"])
class TestNoaaFeedsWithManyAsking:
    async def test_one_download_for_all_who_ask_together(self, monkeypatch, name):
        module, lock, cache, fetch, answer = _feed(name)
        monkeypatch.setattr(module, cache, None)
        monkeypatch.setattr(module, lock, asyncio.Lock())
        asked = []

        async def handler(request):
            asked.append(request)
            await asyncio.sleep(0.01)  # let the other requests in
            return httpx.Response(200, **answer)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await asyncio.gather(*(fetch(client) for _ in range(5)))
        assert len(asked) == len({r.url for r in asked})  # each file once

    async def test_a_failed_first_download_is_not_tried_again_at_once(
        self, monkeypatch, name
    ):
        module, _, cache, fetch, _ = _feed(name)
        monkeypatch.setattr(module, cache, None)
        asked = []
        async with httpx.AsyncClient(transport=_failing(asked, (503, b""))) as client:
            with pytest.raises(httpx.HTTPStatusError):
                await fetch(client)
            with pytest.raises(RuntimeError):
                await fetch(client)
        assert len(asked) == 1

    async def test_a_download_that_never_ends_is_given_up(self, monkeypatch, name):
        """NOAA sends a little now and then: no read is late, and the lock is held."""
        module, lock, cache, fetch, _ = _feed(name)
        monkeypatch.setattr(module, cache, None)
        monkeypatch.setattr(module, lock, asyncio.Lock())
        monkeypatch.setattr(module, "_DOWNLOAD_SECONDS", 0.01)

        async def handler(request):
            await asyncio.sleep(5)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            results = await asyncio.gather(
                *(fetch(client) for _ in range(3)), return_exceptions=True
            )
        assert [type(r) for r in results] == [TimeoutError, RuntimeError, RuntimeError]


class TestSolarWind:
    def test_means_of_five_minutes_from_the_active_spacecraft(self):
        import json

        rows = [
            _wind_row("2026-12-31T06:06:00", bz=-3.0, speed=None, density=None),
            _wind_row("2026-12-31T06:05:00", bz=-5.0),
            _wind_row("2026-12-31T06:05:00", active=False, bz=20.0),
            _wind_row("2026-12-31T06:01:00", bz=2.0),
            _wind_row(
                "2026-12-31T06:02:00", bz=-9999.9, speed=-9999.9, density=-9999.9
            ),
            _wind_row("2026-12-30T23:00:00", bz=9.0),  # more than 6 h before
        ]
        feed = json.dumps(rows).encode()
        power = "# a comment\n2026-12-31_06:00    2026-12-31_06:47      19      17\n2026-12-31_06:05    2026-12-31_06:52      n/a      n/a\n"
        steps = solar_wind._parse_wind(feed, feed, power)
        at = dt.datetime(2026, 12, 31, 6, 0, tzinfo=dt.UTC)
        assert steps == [
            solar_wind.WindStep(at, 2.0, 500.0, 3.0, 19.0, 17.0),
            solar_wind.WindStep(
                at + dt.timedelta(minutes=5), -4.0, 500.0, 3.0, None, None
            ),
        ]

    async def test_a_feed_that_stopped_is_an_error(self, monkeypatch):
        monkeypatch.setattr(solar_wind, "_cache", None)
        old = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=40)
        rows = [_wind_row(old.strftime("%Y-%m-%dT%H:%M:00"))]
        transport = httpx.MockTransport(lambda r: httpx.Response(200, json=rows))
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(RuntimeError, match="solar wind ends"):
                await solar_wind.fetch_solar_wind(client)

    async def test_the_power_from_before_midnight_utc_is_kept(self, monkeypatch):
        """NOAA's file starts anew at 00 UTC: the chart went blank every evening in the US."""
        monkeypatch.setattr(solar_wind, "_cache", None)
        now = dt.datetime.now(dt.UTC)
        new = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
        old = new - dt.timedelta(minutes=5)
        rows = [_wind_row(t.strftime("%Y-%m-%dT%H:%M:00")) for t in (old, new)]
        line = "{0:%Y-%m-%d_%H:%M}    {0:%Y-%m-%d_%H:%M}      {1}      {2}\n".format
        files = [line(old, 36, 31), line(new, 40, 35)]  # before and after midnight

        def answer(request):
            if request.url.path.endswith(".txt"):
                return httpx.Response(200, text=files.pop(0))
            return httpx.Response(200, json=rows)

        real = httpx.AsyncClient
        monkeypatch.setattr(
            solar_wind.httpx,
            "AsyncClient",
            lambda: real(transport=httpx.MockTransport(answer)),
        )
        await solar_wind.refresh_job()
        await solar_wind.refresh_job()  # asks again though its copy is fresh
        assert files == []
        steps = solar_wind._cache[0]
        assert [(s.power, s.power_south) for s in steps] == [(36.0, 31.0), (40.0, 35.0)]
        await solar_wind.refresh_job()  # no answer: a warning, and the copy stays
        assert solar_wind._cache[0] == steps

    async def test_a_failed_refresh_keeps_the_last_wind(self, monkeypatch):
        now = dt.datetime.now(dt.UTC)
        held = [solar_wind.WindStep(now, -4.0, 500.0, 3.0, 19.0, 17.0)]
        monkeypatch.setattr(solar_wind, "_cache", (held, now))
        asked = []
        async with httpx.AsyncClient(transport=_failing(asked, (503, b""))) as client:
            assert await solar_wind.fetch_solar_wind(client) == held
            assert await solar_wind.fetch_solar_wind(client) == held
        assert len(asked) == 1


class TestStormWatch:
    def test_a_new_watch_replaces_the_days_it_lists_and_keeps_todays_storm(self):
        days = (
            "Dec 31:  G1 (Minor)   Jan 01 :  G2 (Moderate)   Jan 02:  None (Below G1)"
        )
        data = [
            _watch(1149, "2026-12-30 19:52:12.017", days),
            _watch(
                1148,
                "2026-12-29 22:11:20.893",
                "Dec 30:  G3 (Strong)   Dec 31:  G4 (Severe)   Jan 02:  G1 (Minor)",
            ),
            {"issue_datetime": "2026-12-30 20:00:00", "message": "ALERT: other"},
        ]
        assert solar_wind._parse_watch(data) == [
            (dt.date(2026, 12, 30), 3),  # issued on it, so 1149 does not list it
            (dt.date(2026, 12, 31), 1),
            (dt.date(2027, 1, 1), 2),  # a January in a December watch
        ]
        assert solar_wind._parse_watch([]) == []

    def test_a_watch_that_cannot_be_read_is_an_error_until_it_is_old(self):
        odd = _watch(1140, "2026-12-20 20:00:00.000", "21 December: G2")
        with pytest.raises(ValueError, match="no days"):
            solar_wind._parse_watch([odd])
        new = _watch(1149, "2026-12-30 19:52:12.017", "Dec 31:  G1 (Minor)")
        assert solar_wind._parse_watch([odd, new]) == [(dt.date(2026, 12, 31), 1)]

    @pytest.mark.parametrize("cancels, left", [(1149, 0), (1148, 1)])
    def test_a_cancellation_ends_only_the_watch_it_names(self, cancels, left):
        data = [
            _watch(1149, "2026-12-30 19:52:12.017", "Dec 31:  G1 (Minor)"),
            _watch(1150, "2026-12-30 21:00:00.000", "Dec 31  : G1 (Minor)", cancels),
        ]
        assert len(solar_wind._parse_watch(data)) == left

    async def test_days_that_are_over_are_left_out(self, monkeypatch):
        now = dt.datetime.now(dt.UTC)
        today, day = now.date(), dt.timedelta(days=1)
        later = now + dt.timedelta(hours=1)

        async def watch(days):
            monkeypatch.setattr(solar_wind, "_watch_cache", (days, later))
            async with httpx.AsyncClient() as client:
                return await solar_wind.fetch_storm_watch(client)

        got = await watch([(today - day, 3), (today, 1), (today + day, 2)])
        assert got is not None
        assert (got.level, got.end - got.start) == (2, 2 * day)
        assert got.start.date() == today and got.start.hour == 0
        assert await watch([(today - day, 3)]) is None


# ── Light-pollution lookup: the raster's cells are NASA's pixels ──────────────


class TestLightPollutionLookup:
    """A cell begins at a multiple of 0.1 degrees; its centre is half a cell on."""

    CENTRE = (40.65, -111.85)  # of row 493, column 681

    @pytest.fixture()
    def one_lit_cell(self, monkeypatch):
        from opennight.factors import light_pollution

        grid = np.ones((1800, 3600), dtype=np.float32)
        grid[493, 681] = 9.0
        monkeypatch.setattr(light_pollution, "_grid", grid)
        return lambda lat, lon: light_pollution.fetch_light_pollution(lat, lon).bortle

    def test_the_centre_of_a_cell_reads_that_cell(self, one_lit_cell):
        lat, lon = self.CENTRE
        assert one_lit_cell(lat, lon) == pytest.approx(9.0)
        for dlat, dlon in [(0.1, 0.0), (-0.1, 0.0), (0.0, 0.1), (0.0, -0.1)]:
            assert one_lit_cell(lat + dlat, lon + dlon) == pytest.approx(1.0)

    def test_the_same_distance_either_side_reads_the_same(self, one_lit_cell):
        lat, lon = self.CENTRE
        north, south = one_lit_cell(lat + 0.03, lon), one_lit_cell(lat - 0.03, lon)
        east, west = one_lit_cell(lat, lon + 0.03), one_lit_cell(lat, lon - 0.03)
        assert north == pytest.approx(south) == pytest.approx(east)
        assert east == pytest.approx(west) == pytest.approx(1 + 8 * 0.7)

    def test_a_node_reads_the_four_cells_that_touch_it(self, one_lit_cell):
        # What the public pages ask for: the place rounded to 0.1 degrees.
        for lat, lon in [
            (40.7, -111.9),
            (40.7, -111.8),
            (40.6, -111.9),
            (40.6, -111.8),
        ]:
            assert one_lit_cell(lat, lon) == pytest.approx((9 + 1 + 1 + 1) / 4)

    def test_arrays_of_places(self, one_lit_cell):
        lat, lon = np.array([40.65, 40.7, 40.75]), np.full(3, -111.85)
        assert one_lit_cell(lat, lon) == pytest.approx([9.0, 5.0, 1.0])

    def test_the_edges_of_the_world(self, monkeypatch):
        from opennight.factors import light_pollution

        grid = np.ones((1800, 3600), dtype=np.float32)
        grid[900, 0] = 9.0  # just east of 180 W, just south of the equator
        monkeypatch.setattr(light_pollution, "_grid", grid)
        read = lambda lat, lon: light_pollution.fetch_light_pollution(lat, lon).bortle  # noqa: E731
        assert read(90.0, -180.0) == read(-90.0, 180.0) == 1.0
        # Longitude wraps: the cell is as near from the west of the line.
        assert read(-0.05, 180.0) == read(-0.05, -180.0) == pytest.approx(5.0)
        assert read(-0.05, 179.97) == pytest.approx(read(-0.05, -179.87))


# ── Light-pollution raster: night lights spread into sky glow ─────────────────


class TestSkyGlowRaster:
    """data/download_bortle.py: the maths that turns night lights into Bortle classes."""

    @pytest.fixture(scope="class")
    def script(self):
        import importlib.util
        from pathlib import Path

        spec = importlib.util.spec_from_file_location(
            "download_bortle",
            Path(__file__).parent.parent / "data" / "download_bortle.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    @staticmethod
    def _cell(lat, lon):
        return round((90 - lat) / 0.1), round((lon + 180) / 0.1)

    def test_a_city_lights_the_sky_of_the_dark_fields_around_it(self, script):
        import numpy as np

        pixels = np.zeros((1800, 3600))
        i, j = self._cell(40.8, -111.9)
        pixels[i - 1 : i + 2, j - 1 : j + 2] = 255.0  # a city about 30 km across
        bortle = script.ratio_to_bortle(script.sky_brightness_ratio(pixels))
        # 0, 25, 85 and 170 km east of the centre: unlit ground, fading glow.
        assert bortle[i, j] > bortle[i, j + 3] > bortle[i, j + 10] > bortle[i, j + 20]
        assert bortle[i, j] > 7.0
        assert bortle[i, j + 3] > 5.0  # the field beside the city is not a dark site
        assert bortle[i, j + 20] < 3.0
        assert bortle[i, j + 40] == 1.0  # 340 km: beyond the cut-off
        assert bortle[self._cell(-30.0, 20.0)] == 1.0

    def test_distance_is_in_km_so_cells_narrow_toward_the_pole(self, script):
        import numpy as np

        pixels = np.zeros((1800, 3600))
        i, j = self._cell(60.0, 10.0)  # cos 60° = 0.5: a cell is half as wide as tall
        pixels[i, j] = 255.0
        ratio = script.sky_brightness_ratio(pixels)
        assert ratio[i, j + 6] == pytest.approx(ratio[i + 3, j], rel=0.05)
        assert ratio[i, j + 3] > 2 * ratio[i + 3, j]

    def test_glow_crosses_the_date_line(self, script):
        import numpy as np

        pixels = np.zeros((1800, 3600))
        i = self._cell(0.0, 0.0)[0]
        pixels[i, 0] = 255.0  # 180°W
        ratio = script.sky_brightness_ratio(pixels)
        assert ratio[i, 3599] == pytest.approx(ratio[i, 1])
        assert ratio[i, 3599] > 0

    def test_class_follows_the_sky_brightness(self, script):
        import numpy as np

        ratio = np.array([0.0, 0.05, 1.0, 10 ** (0.4 * 4.0) - 1.0, 1e4])
        bortle = script.ratio_to_bortle(ratio)
        assert bortle[0] == 1.0  # natural sky
        assert bortle[3] == pytest.approx(8.0)  # 18.0 mag/arcsec²
        assert bortle[4] == 9.0
        assert list(bortle) == sorted(bortle)


class TestSelectKp:
    def _payload(self):
        return {
            "datetime": [
                "2026-07-04T00:00:00Z",
                "2026-07-04T03:00:00Z",
                "2026-07-04T06:00:00Z",
                "2026-07-04T09:00:00Z",
            ],
            "Kp": [5.667, 7.333, 6.333, 4.333],
        }

    def test_picks_interval_containing_time(self):
        # 05:00 falls in the 03:00-06:00 interval -> 7.333.
        when = dt.datetime(2026, 7, 4, 5, 0)
        assert _select_kp(self._payload(), when) == pytest.approx(7.333)

    @pytest.mark.parametrize(
        "when",
        [
            dt.datetime(2026, 7, 3, 23, 0),  # before the first block
            dt.datetime(2026, 7, 4, 12, 0),  # the block after the last
            dt.datetime(2026, 7, 4, 20, 0),  # hours after it
        ],
    )
    def test_a_time_in_no_block_of_the_answer_gets_none(self, when):
        """Not the nearest block's value: Kp of another 3 hours is another storm phase."""
        assert _select_kp(self._payload(), when) is None

    @pytest.mark.parametrize(
        "answer,kp",
        [
            ({"datetime": ["2026-07-04T03:00:00Z"], "Kp": [7.333]}, 7.333),
            # Another way to write the same time is still read.
            ({"datetime": ["2026-07-04T03:00:00.000Z"], "Kp": [7.333]}, 7.333),
            (
                {"datetime": ["2026-07-04T00:00:00Z"], "Kp": [5.667]},
                None,
            ),  # no such block
            ({"datetime": ["2026-07-04T03:00:00Z"], "Kp": [None]}, None),  # not out yet
            ({"datetime": ["4 July 2026, 03 UT"], "Kp": [7.333]}, None),  # unreadable
            ({}, None),
        ],
    )
    async def test_the_archive_answers_none_rather_than_another_block(self, answer, kp):
        """Whatever GFZ sends, the caller gets this block's Kp or waits."""
        transport = httpx.MockTransport(lambda r: httpx.Response(200, json=answer))
        async with httpx.AsyncClient(transport=transport) as client:
            got = await kp_module.fetch_kp_archive(client, dt.datetime(2026, 7, 4, 5))
        assert got == (kp if kp is None else pytest.approx(kp))

    def test_the_last_minute_of_a_block_and_the_first_of_the_next(self):
        assert _select_kp(
            self._payload(), dt.datetime(2026, 7, 4, 2, 59, 59)
        ) == pytest.approx(5.667)
        assert _select_kp(
            self._payload(), dt.datetime(2026, 7, 4, 3, 0)
        ) == pytest.approx(7.333)

    def test_empty_payload_returns_none(self):
        assert (
            _select_kp({"datetime": [], "Kp": []}, dt.datetime(2026, 7, 4, 5, 0))
            is None
        )
