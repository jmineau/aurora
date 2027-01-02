"""The hourly "tonight" outlook: pure scoring and the public endpoint (no network)."""

import datetime as dt
from itertools import pairwise

import pytest

from opennight.checker import AuroraChecker
from opennight.factors.kp_outlook import KpStep
from opennight.factors.terrain import TerrainResult
from opennight.public import api as public_api
from opennight.public import common, tonight
from tests.test_dashboard import point_checker, web  # noqa: F401 - shared fixtures

UTC = dt.UTC
LAT, LON = 41.7, -111.8  # Logan, UT (UTC-7)
EVENING = dt.datetime(2026, 12, 10, 1, 30, tzinfo=UTC)  # 18:30 MST, dusk
NOON = dt.datetime(2026, 12, 9, 19, 0, tzinfo=UTC)  # 12:00 MST
FLAT = TerrainResult(elevation_m=1400.0, horizon_deg=0.0)


def hourly(start: dt.datetime, values: dict) -> dict:
    """An Open-Meteo location with 48 hourly steps from *start*'s midnight; values are constants or lists."""
    day = start.replace(hour=0, minute=0)
    times = [
        (day + dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(48)
    ]
    return {
        "hourly": {"time": times}
        | {k: v if isinstance(v, list) else [v] * 48 for k, v in values.items()}
    }


def clear(start: dt.datetime, cloud=0) -> dict:
    return hourly(
        start,
        {
            "cloud_cover": cloud,
            "cloud_cover_low": cloud,
            "cloud_cover_mid": 0,
            "cloud_cover_high": 0,
            "total_column_integrated_water_vapour": 8.0,
        },
    )


def aod(start: dt.datetime) -> dict:
    return hourly(start, {"aerosol_optical_depth": 0.05})


def steps(
    kp_by_hour: dict[int, float], day=dt.datetime(2026, 12, 10, tzinfo=UTC)
) -> list[KpStep]:
    return [
        KpStep(time=day + dt.timedelta(hours=h), kp=kp, kind="predicted")
        for h, kp in sorted(kp_by_hour.items())
    ]


def run(now=EVENING, kp=None, weather=None, terrain=FLAT):
    kp = kp or steps({0: 7.0})
    weather = weather or [clear(now), clear(now)]
    return tonight.outlook(
        AuroraChecker(), LAT, LON, now, kp, weather, aod(now), terrain, 3.0
    )


class TestNightHours:
    def test_from_now_until_sunrise_when_it_is_dark(self):
        hours = tonight.night_hours(LAT, LON, EVENING)
        assert hours[0] == EVENING.replace(minute=0)
        assert 12 <= len(hours) <= 15  # a December night at 42 N
        assert all(b - a == dt.timedelta(hours=1) for a, b in pairwise(hours))

    def test_at_noon_it_is_the_coming_night_only(self):
        hours = tonight.night_hours(LAT, LON, NOON)
        assert hours[0] > NOON + dt.timedelta(hours=4) and hours[
            -1
        ] < NOON + dt.timedelta(hours=21)

    def test_just_after_sunrise_it_is_the_coming_night(self):
        # Salt Lake City, where the sun rises at 14:50 UTC.
        def hours(minute):
            now = dt.datetime(2026, 12, 27, 14, minute, tzinfo=UTC)
            return tonight.night_hours(40.76, -111.89, now)

        last_night = dt.datetime(2026, 12, 27, 14, tzinfo=UTC)
        assert hours(45) == [last_night]
        after = hours(55)
        assert after[0] == dt.datetime(2026, 12, 28, 1, tzinfo=UTC)
        assert after[-1] == dt.datetime(2026, 12, 28, 14, tzinfo=UTC)

    def test_midnight_sun_has_no_night(self):
        assert (
            tonight.night_hours(78.2, 15.6, dt.datetime(2026, 6, 21, 12, tzinfo=UTC))
            == []
        )


def test_kp_at_picks_the_containing_step_and_holds_the_last():
    s = steps({0: 2.0, 3: 5.0})
    day = dt.datetime(2026, 12, 10, tzinfo=UTC)
    assert tonight.kp_at(s, day + dt.timedelta(hours=2, minutes=59)) == 2.0
    assert tonight.kp_at(s, day + dt.timedelta(hours=3)) == 5.0
    assert tonight.kp_at(s, day + dt.timedelta(hours=40)) == 5.0
    assert tonight.kp_at(s, day - dt.timedelta(hours=1)) is None


class TestOutlook:
    def test_storm_on_a_clear_night_scores_and_quiet_does_not(self):
        storm, quiet = run(), run(kp=steps({0: 1.0}))
        assert max(h.score for h in storm) > 20
        assert max(h.score for h in quiet) < max(h.score for h in storm) / 4

    def test_follows_the_kp_forecast_hour_by_hour(self):
        hours = run(kp=steps({0: 2.0, 6: 8.0}))  # storm arrives at 06 UTC
        before = [h for h in hours if h.time.hour < 6 and h.time.day == 10]
        after = [h for h in hours if 6 <= h.time.hour < 12]
        assert {h.kp for h in before} == {2.0} and {h.kp for h in after} == {8.0}
        assert max(h.score for h in before) < min(
            h.score for h in after if h.dark == 1.0
        )

    def test_follows_the_cloud_forecast_hour_by_hour(self):
        cover = [100] * 6 + [0] * 42  # overcast until 06 UTC, then clear
        cloudy = hourly(
            EVENING,
            {
                "cloud_cover": cover,
                "cloud_cover_low": cover,
                "cloud_cover_mid": 0,
                "cloud_cover_high": 0,
                "total_column_integrated_water_vapour": 8.0,
            },
        )
        hours = run(weather=[cloudy, cloudy])
        assert all(
            h.score == 0 and h.cloud == 100
            for h in hours
            if h.time.hour < 6 and h.time.day == 10
        )
        assert any(h.score > 20 and h.cloud == 0 for h in hours)

    def test_a_ridge_to_the_north_hides_a_low_aurora(self):
        assert max(
            h.score
            for h in run(kp=steps({0: 4.0}), terrain=TerrainResult(1400.0, 12.0))
        ) < max(h.score for h in run(kp=steps({0: 4.0})))

    def test_hours_past_the_start_of_the_kp_series_only(self):
        assert run(kp=steps({5: 7.0}))[0].time.hour == 5


@pytest.fixture
def upstream(web, monkeypatch):
    """Stub the upstream fetches and pin the endpoint's clock to EVENING, so the night it scores does not depend on when the tests run."""
    calls = {"weather": 0, "terrain": 0}

    async def kp(client):
        return steps({0: 7.0})

    async def forecast(client, lat, lon):
        calls["weather"] += 1
        return [clear(EVENING), clear(EVENING)]

    async def aod_forecast(client, lat, lon):
        return aod(EVENING)

    async def fetch_terrain(client, lat, lon):
        calls["terrain"] += 1
        return FLAT

    real_outlook = tonight.outlook

    def outlook_at_evening(checker, lat, lon, now, *rest):
        return real_outlook(checker, lat, lon, EVENING, *rest)

    monkeypatch.setattr(public_api, "fetch_kp_outlook", kp)
    monkeypatch.setattr(public_api.weather, "fetch_forecast", forecast)
    monkeypatch.setattr(public_api.aod, "fetch_aod_forecast", aod_forecast)
    monkeypatch.setattr(public_api.terrain, "fetch_terrain", fetch_terrain)
    monkeypatch.setattr(tonight, "outlook", outlook_at_evening)
    return calls


class TestEndpoint:
    def test_hours_best_timezone_and_cache(self, web, upstream):
        r = web.get("/api/public/tonight?lat=41.74&lon=-111.83")
        assert r.status_code == 200 and "max-age" in r.headers["cache-control"]
        d = r.json()
        assert (d["lat"], d["lon"]) == (41.7, -111.8) and d[
            "timezone"
        ] == "America/Denver"
        assert len(d["hours"]) >= 8 and set(d["hours"][0]) == {
            "time",
            "score",
            "kp",
            "aurora",
            "cloud",
            "moon",
            "dark",
        }
        best = max(d["hours"], key=lambda h: h["score"])
        assert best["score"] > 20 and d["best"] == best["time"]
        web.get("/api/public/tonight?lat=41.7&lon=-111.8")
        assert upstream["weather"] == 1

    def test_no_best_hour_on_a_quiet_night(self, web, upstream, monkeypatch):
        async def quiet(client):
            return steps({0: 0.0}, day=dt.datetime(2026, 1, 1, tzinfo=UTC))

        monkeypatch.setattr(public_api, "fetch_kp_outlook", quiet)
        d = web.get("/api/public/tonight?lat=30&lon=-100").json()
        assert d["hours"] and d["best"] is None

    def test_reuses_the_terrain_of_a_checked_point(self, web, upstream, point_checker):
        web.get("/api/public/point?lat=41.7&lon=-111.8")
        # Even if other outlooks have evicted its terrain, a fresh check suffices.
        public_api._terrain_cache.clear()
        assert web.get("/api/public/tonight?lat=41.7&lon=-111.8").status_code == 200
        assert upstream["terrain"] == 0
        assert public_api._terrain_cache.get((41.7, -111.8)) is None
        web.get("/api/public/tonight?lat=45&lon=-100")
        assert upstream["terrain"] == 1

    def test_terrain_outlives_both_forecasts(self, web, upstream, point_checker):
        web.get("/api/public/point?lat=41.7&lon=-111.8")
        public_api._point_cache.clear()
        for _ in range(2):
            public_api._tonight_cache.clear()
            for lat in (41.7, 45):
                assert (
                    web.get(f"/api/public/tonight?lat={lat}&lon=-111.8").status_code
                    == 200
                )
        assert upstream == {"weather": 4, "terrain": 1}

    def test_shares_the_point_budget(self, web, upstream, monkeypatch):
        monkeypatch.setattr(
            public_api, "_point_budget", common.Budget(per_minute=1, per_day=10)
        )
        assert web.get("/api/public/tonight?lat=41.7&lon=-111.8").status_code == 200
        r = web.get("/api/public/tonight?lat=50&lon=-100")
        assert r.status_code == 429 and "retry-after" in r.headers

    def test_a_freshly_checked_point_is_not_charged_twice(
        self, web, upstream, point_checker, monkeypatch
    ):
        budget = common.Budget(per_minute=1, per_day=1)
        monkeypatch.setattr(public_api, "_point_budget", budget)
        assert web.get("/api/public/point?lat=41.7&lon=-111.8").status_code == 200
        assert web.get("/api/public/tonight?lat=41.7&lon=-111.8").status_code == 200
        # A point check past its TTL no longer covers the outlook.
        public_api._tonight_cache.clear()
        monkeypatch.setattr(public_api._point_cache, "ttl_s", 0.0)
        assert web.get("/api/public/tonight?lat=41.7&lon=-111.8").status_code == 429

    def test_upstream_failure_is_502_without_detail(self, web, upstream, monkeypatch):
        async def boom(client, lat, lon):
            raise RuntimeError("secret upstream detail")

        monkeypatch.setattr(public_api.weather, "fetch_forecast", boom)
        r = web.get("/api/public/tonight?lat=41.7&lon=-111.8")
        assert r.status_code == 502 and "secret" not in r.text
