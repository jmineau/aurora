"""Public dashboard API, the grid behind it, and the admin page.

No network: NOAA and Open-Meteo are replaced by fakes (function-level, or an
httpx.MockTransport for the batched fetchers), and the geocoder is stubbed.
"""

import datetime as dt
import json

import httpx
import pytest

from aurora import admin, grid, public_api
from aurora.config import Settings, settings
from aurora.db import AlertLog, InReachConversation, Subscription
from aurora.factors import kp_outlook
from aurora.factors.ovation import _build_interpolator

NIGHT = dt.datetime(2026, 12, 10, 8, 0, tzinfo=dt.timezone.utc)   # 01:00 MST
DAY = dt.datetime(2026, 12, 10, 20, 0, tzinfo=dt.timezone.utc)    # 13:00 MST

PHONE = "+15551234567"
EMAIL = "private.person@example.com"
INREACH_KEY = "conv-0123456789abcdef-SECRET"
INREACH_TOKEN = "Tok_SECRET_abcdefghij"
PENDING_KEY = "conv-pending-ZZZZ-SECRET"
PENDING_TOKEN = "Tok_PENDING_klmnopqrst"
ADMIN_PW = "correct horse battery"


def make_interp(prob: float = 80.0, from_lat: int = 55):
    """A synthetic OVATION grid: *prob* at every longitude poleward of *from_lat* N."""
    coords = [[lon, lat, prob] for lon in range(0, 360) for lat in range(from_lat, 86)]
    return _build_interpolator({"coordinates": coords})


def make_sw(kp: float = 6.33, **kw) -> grid.SpaceWeather:
    return grid.SpaceWeather(interp=make_interp(**kw), observation_time=NIGHT, forecast_time=NIGHT, kp=kp)


def make_weather(n: int, cloud: float = 0.0, when: dt.datetime = NIGHT) -> grid.CellWeather:
    day = when.strftime("%Y-%m-%d")
    times = [f"{day}T{h:02d}:00" for h in range(24)]
    return grid.CellWeather(
        fetched_at=when, times=times, cloud=[[cloud] * 24 for _ in range(n)],
        aod_times=times, aod=[[0.05] * 24 for _ in range(n)],
    )


SPEC = grid.GridSpec(40.0, 50.0, 5.0, -120.0, -100.0, 10.0)  # 2 x 2 cells


@pytest.fixture
def web(api, monkeypatch, tmp_path):
    """The API client with a 2x2 grid and every upstream replaced by a fake."""
    grid.reset_caches()
    monkeypatch.setattr(grid, "_ELEVATION_CACHE", tmp_path / "grid_elevation.json")
    public_api.reset_caches()
    for name, value in zip(
        ("grid_lat_min", "grid_lat_max", "grid_lat_step", "grid_lon_min", "grid_lon_max", "grid_lon_step"),
        (SPEC.lat_min, SPEC.lat_max, SPEC.lat_step, SPEC.lon_min, SPEC.lon_max, SPEC.lon_step),
    ):
        monkeypatch.setattr(settings, name, value)

    calls = {"sw": 0, "weather": 0, "elevation": 0, "fail": False}

    async def fake_sw(client):
        calls["sw"] += 1
        if calls["fail"]:
            raise httpx.ConnectError("NOAA is down")
        return make_sw()

    async def fake_weather(client, points):
        calls["weather"] += 1
        return make_weather(len(points), when=dt.datetime.now(dt.timezone.utc))

    async def fake_elevation(client, points):
        calls["elevation"] += 1
        return [1500.0] * len(points)

    monkeypatch.setattr(grid, "space_weather", fake_sw)
    monkeypatch.setattr(grid, "fetch_cell_weather", fake_weather)
    monkeypatch.setattr(grid, "fetch_cell_elevation", fake_elevation)
    api.calls = calls
    yield api
    grid.reset_caches()
    public_api.reset_caches()


@pytest.fixture
def seeded(memory_db):
    """Subscribers on every channel, a paired and a pending inReach, and a log row."""
    subs = [
        Subscription(channel="sms", recipient=PHONE, address="Logan, UT", lat=41.7, lon=-111.8, threshold=30),
        Subscription(channel="email", recipient=EMAIL, address="Bozeman, MT", lat=45.7, lon=-111.0, threshold=40),
        Subscription(channel="inreach", recipient=INREACH_KEY, address="BWCA", lat=48.0, lon=-91.0, threshold=20),
    ]
    memory_db.add_all(subs)
    memory_db.add_all([
        InReachConversation(conversation_key=INREACH_KEY, latest_token=INREACH_TOKEN,
                            latest_message_guid="guid-1", sender="paired@example.com"),
        InReachConversation(conversation_key=PENDING_KEY, latest_token=PENDING_TOKEN,
                            latest_message_guid="guid-2", sender="newdevice@example.com",
                            last_message="<script>alert(1)</script> pair me"),
    ])
    memory_db.flush()
    memory_db.add(AlertLog(subscription_id=subs[0].id, ovation_prob=60, kp_index=6.3, cloud_cover=10,
                           visibility_score=44.0, alerted=True))
    memory_db.add(AlertLog(subscription_id=subs[1].id, ovation_prob=5, kp_index=2.0, cloud_cover=90,
                           visibility_score=0.4, alerted=False))
    memory_db.commit()
    return memory_db


SECRETS = (PHONE, PHONE[-10:], EMAIL, "private.person", INREACH_KEY, INREACH_TOKEN, PENDING_KEY, PENDING_TOKEN,
           "newdevice@example.com", "pair me")


# ── Pure grid maths ───────────────────────────────────────────────────────────

class TestComputeGrid:
    def _grid(self, when=NIGHT, cloud=0.0, **sw):
        n = len(SPEC.points())
        return grid.compute_grid(SPEC, make_sw(**sw), make_weather(n, cloud, when), [1500.0] * n, [3.0] * n, when)

    def test_shape_and_ranges(self):
        g = self._grid()
        assert g.lats == [42.5, 47.5] and g.lons == [-115.0, -105.0]
        assert len(g.score) == 2 and all(len(row) == 2 for row in g.score)
        assert all(0 <= v <= 100 for row in g.score for v in row)
        assert not g.calibrated and not g.stale

    def test_dark_clear_storm_scores_and_poleward_cell_scores_more(self):
        g = self._grid()
        assert g.dark[1][0] == 1.0
        assert g.aurora[1][0] == 80          # oval at 55N is above the horizon from 47.5N
        assert g.score[1][0] > 10
        assert g.score[1][0] >= g.score[0][0]

    def test_overcast_is_zero(self):
        assert all(v == 0 for row in self._grid(cloud=100.0).score for v in row)

    def test_daylight_is_zero(self):
        g = self._grid(when=DAY)
        assert all(v == 0 for row in g.score for v in row)
        assert all(v == 0 for row in g.dark for v in row)

    def test_no_aurora_is_zero(self):
        assert all(v == 0 for row in self._grid(prob=0.0).score for v in row)

    def test_matches_the_alert_scorer(self):
        """A cell is scored by compute_score itself, not a re-implementation."""
        from aurora.factors.moon import fetch_moon
        from aurora.score import FactorBundle, compute_score

        g = self._grid()
        lat, lon = g.lats[1], g.lons[0]
        bundle = FactorBundle(
            ovation_prob=80.0, kp_index=6.33, cloud_cover=0.0, aod=0.05, elevation_m=1500.0,
            moon_illumination=fetch_moon(NIGHT, lat, lon).effective_illumination, bortle=3.0,
            pwv_mm=20.0, horizon_deg=0.0, lat=lat, lon=lon, when=NIGHT,
        )
        assert g.score[1][0] == round(compute_score(bundle, settings).visibility_score)


class TestOvalSummary:
    def test_summary(self):
        s = grid.ovation_summary(make_interp(prob=70.0, from_lat=60))
        assert s.north_max_pct == 70.0 and s.north_edge_lat == 60.0
        assert s.south_max_pct == 0.0 and s.south_edge_lat is None

    def test_quiet_oval_has_no_edge(self):
        assert grid.ovation_summary(make_interp(prob=4.0)).north_edge_lat is None

    def test_cells_are_thinned_and_wrapped(self):
        cells = grid.oval_cells(make_interp(prob=70.0, from_lat=60))
        assert cells and all(p == 70 for _, _, p in cells)
        assert all(-180 <= lon < 180 for _, lon, _ in cells)
        assert min(lat for lat, _, _ in cells) == 60.0   # blocks start on even latitudes
        assert len(cells) < 180 * 20

    def test_below_threshold_is_dropped(self):
        assert grid.oval_cells(make_interp(prob=3.0)) == []


class TestBatchedFetch:
    def _client(self, handler):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def test_weather_is_chunked_and_ordered(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            lats = request.url.params["latitude"].split(",")
            var = request.url.params["hourly"]
            seen.append((request.url.host, len(lats)))
            body = [{"hourly": {"time": ["2026-12-10T08:00"], var: [float(la)]}} for la in lats]
            return httpx.Response(200, json=body if len(body) > 1 else body[0])

        points = [(float(i) / 10, -100.0) for i in range(201)]
        async with self._client(handler) as client:
            w = await grid.fetch_cell_weather(client, points)
        assert [n for _, n in seen] == [100, 100, 1, 100, 100, 1]
        assert seen[0][0] == "api.open-meteo.com" and seen[-1][0] == "air-quality-api.open-meteo.com"
        assert [c[0] for c in w.cloud] == [p[0] for p in points]
        assert len(w.aod) == 201 and w.times == ["2026-12-10T08:00"]

    async def test_wrong_location_count_is_an_error(self):
        def handler(request):
            return httpx.Response(200, json=[{"hourly": {"time": ["t"], "cloud_cover": [1]}}])

        async with self._client(handler) as client:
            with pytest.raises(ValueError):
                await grid.fetch_cell_weather(client, [(1.0, 1.0), (2.0, 2.0)])

    async def test_elevation(self):
        def handler(request):
            n = len(request.url.params["latitude"].split(","))
            return httpx.Response(200, json={"elevation": [None] + [-5.0] * (n - 2) + [1200.0]})

        async with self._client(handler) as client:
            out = await grid.fetch_cell_elevation(client, [(1.0, 1.0), (2.0, 2.0), (3.0, 3.0)])
        assert out == [0.0, 0.0, 1200.0]

    async def test_requests_are_paced_under_the_per_minute_limit(self, monkeypatch):
        """A burst that would pass Open-Meteo's limit waits instead (the alert checks share it)."""
        grid._spent.clear()
        clock = {"t": 1000.0}
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            clock["t"] += seconds

        monkeypatch.setattr(grid.time, "monotonic", lambda: clock["t"])
        monkeypatch.setattr(grid.asyncio, "sleep", fake_sleep)
        for _ in range(4):
            await grid._pace("api.open-meteo.com", 100)
        assert sleeps == []                                   # 400 fits in the minute
        await grid._pace("air-quality-api.open-meteo.com", 100)
        assert sleeps == []                                   # hosts are counted separately
        await grid._pace("api.open-meteo.com", 100)
        assert len(sleeps) == 1 and 59 < sleeps[0] <= 61      # the fifth hundred waits a minute
        assert grid._COST_PER_MINUTE < 600
        grid._spent.clear()

    def test_hour_lookup_and_missing_values(self):
        times = ["2026-12-10T07:00", "2026-12-10T08:00", "2026-12-10T09:00"]
        when = NIGHT.replace(minute=40)
        assert grid._at_hour(times, [1.0, 2.0, 3.0], when, -1.0) == 2.0
        assert grid._at_hour(times, [1.0, None, 3.0], when, -1.0) == -1.0
        w = make_weather(1)
        assert w.covers(NIGHT) and not w.covers(NIGHT + dt.timedelta(days=2))


# ── Public endpoints ──────────────────────────────────────────────────────────

class TestConditions:
    def test_ok(self, web):
        r = web.get("/api/public/conditions")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["kp"] == {"value": 6.33, "level": "G2 moderate storm"}
        assert d["ovation"]["north_edge_lat"] == 55.0 and d["ovation"]["north_max_pct"] == 80.0
        assert d["calibration"] == {"active": False, "n_samples": None, "n_positive": None, "trained_at": None}
        assert d["stale"] is False and "max-age" in r.headers["cache-control"]

    def test_upstream_down_without_history_is_503(self, web):
        web.calls["fail"] = True
        r = web.get("/api/public/conditions")
        assert r.status_code == 503 and "NOAA is down" not in r.text

    def test_upstream_down_serves_last_good_as_stale(self, web):
        assert web.get("/api/public/conditions").json()["stale"] is False
        web.calls["fail"] = True
        r = web.get("/api/public/conditions")
        assert r.status_code == 200 and r.json()["stale"] is True and r.json()["kp"]["value"] == 6.33

    @pytest.mark.parametrize("kp,level", [(0.3, "quiet"), (3.0, "unsettled"), (4.7, "active"),
                                           (5.0, "G1 minor storm"), (7.3, "G3 strong storm"), (9.0, "G5 extreme storm")])
    def test_kp_levels(self, kp, level):
        assert public_api.kp_level(kp) == level


class TestGridEndpoint:
    def test_ok_and_cached(self, web):
        r = web.get("/api/public/grid")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["lats"] == [42.5, 47.5] and d["lons"] == [-115.0, -105.0]
        assert d["lat_step"] == 5.0 and d["lon_step"] == 10.0
        for key in ("score", "aurora", "cloud", "dark"):
            assert len(d[key]) == 2 and all(len(row) == 2 for row in d[key])
        assert d["kp"] == 6.33 and d["stale"] is False and d["notes"]

        again = web.get("/api/public/grid").json()
        assert again["computed_at"] == d["computed_at"]
        assert web.calls == {"sw": 1, "weather": 1, "elevation": 1, "fail": False}

    def test_rebuild_reuses_weather_and_static_inputs(self, web, monkeypatch):
        web.get("/api/public/grid")
        monkeypatch.setattr(settings, "grid_ttl_minutes", 0)   # every request rebuilds the grid
        web.get("/api/public/grid")
        assert web.calls["sw"] == 2
        assert web.calls["weather"] == 1 and web.calls["elevation"] == 1

    def test_upstream_down_with_nothing_cached_is_503(self, web):
        web.calls["fail"] = True
        r = web.get("/api/public/grid")
        assert r.status_code == 503 and "NOAA is down" not in r.text
        # ...and the outage is not retried on the very next request.
        web.get("/api/public/grid")
        assert web.calls["sw"] == 1

    def test_upstream_down_serves_the_old_grid_as_stale(self, web, monkeypatch):
        first = web.get("/api/public/grid").json()
        monkeypatch.setattr(settings, "grid_ttl_minutes", 0)
        web.calls["fail"] = True
        r = web.get("/api/public/grid")
        assert r.status_code == 200
        assert r.json()["stale"] is True and r.json()["computed_at"] == first["computed_at"]

    def test_slow_first_build_answers_warming_up_then_serves(self, web, monkeypatch):
        import asyncio

        gate = asyncio.Event()

        async def slow_weather(client, points):
            await gate.wait()
            return make_weather(len(points), when=dt.datetime.now(dt.timezone.utc))

        monkeypatch.setattr(grid, "fetch_cell_weather", slow_weather)
        monkeypatch.setattr(grid, "_WAIT_COLD_S", 0.05)
        r = web.get("/api/public/grid")
        assert r.status_code == 503 and r.headers["retry-after"] == "30"
        assert "being prepared" in r.json()["detail"]
        # A second visitor joins the same build instead of starting another.
        assert web.get("/api/public/grid").status_code == 503
        assert web.calls["sw"] == 1
        monkeypatch.setattr(grid, "_WAIT_COLD_S", 5.0)
        web.portal.call(gate.set)
        assert web.get("/api/public/grid").status_code == 200
        assert web.calls["sw"] == 1

    def test_elevation_is_kept_on_disk_across_restarts(self, web):
        web.get("/api/public/grid")
        assert json.loads(grid._ELEVATION_CACHE.read_text())["elevation"] == [1500.0] * 4
        path = grid._ELEVATION_CACHE
        grid.reset_caches()                       # "restart": memory gone, file kept
        assert grid._ELEVATION_CACHE == path
        assert web.get("/api/public/grid").status_code == 200
        assert web.calls["elevation"] == 1 and web.calls["weather"] == 2

    def test_elevation_file_for_another_grid_is_ignored(self, web):
        grid._ELEVATION_CACHE.write_text(json.dumps({"spec": [0, 1, 1, 0, 1, 1], "elevation": [9.0]}))
        web.get("/api/public/grid")
        assert web.calls["elevation"] == 1

    def test_oval(self, web):
        d = web.get("/api/public/oval").json()
        assert d["step_deg"] == 2 and d["cells"] and len(d["cells"][0]) == 3


class FakeResult:
    def __init__(self, lat, lon, dark=1.0):
        self.lat, self.lon, self.dark = lat, lon, dark

    def to_dict(self):
        return {
            "lat": self.lat, "lon": self.lon, "visibility_score": 37.2, "calibrated": False,
            "kp_index": 6.3, "ovation_probability": 80.0, "aurora_elevation_deg": 4.2,
            "cloud_cover_pct": 60.0, "cloud_poleward_pct": 70.0, "aod_550nm": 0.05,
            "moon_effective": 0.1, "bortle": 3.0, "elevation_m": 1400.0, "horizon_deg": 2.0,
            "forecast_time": NIGHT.isoformat(), "checked_at": NIGHT.isoformat(),
            "factors": {"dark": self.dark, "ovation": 0.8, "kp": 1.0, "cloud": 0.3, "aod": 0.9,
                        "elev": 0.8, "moon": 0.92, "lp": 0.78, "pwv": 0.61, "horiz": 0.9},
            "private_extra": "must not pass through",
        }


@pytest.fixture
def point_checker(web, monkeypatch):
    import aurora.main as main

    seen = []

    async def check(lat, lon, **kw):
        seen.append((lat, lon))
        return FakeResult(lat, lon)

    monkeypatch.setattr(main.checker, "check", check)
    return seen


class TestPoint:
    def test_rounds_caches_and_types(self, web, point_checker):
        r = web.get("/api/public/point", params={"lat": 41.7449, "lon": -111.8338})
        assert r.status_code == 200, r.text
        d = r.json()
        assert (d["lat"], d["lon"]) == (41.7, -111.8)
        assert d["visibility_score"] == 37.2 and d["limiting_factor"] == "cloud"
        assert "private_extra" not in d
        web.get("/api/public/point", params={"lat": 41.71, "lon": -111.79})   # same 0.1° cell
        assert point_checker == [(41.7, -111.8)]

    def test_daylight_is_the_limiting_factor(self):
        assert public_api.limiting_factor({"dark": 0.0, "cloud": 0.1}) == "daylight"

    @pytest.mark.parametrize("params", [{"lat": 91, "lon": 0}, {"lat": 0, "lon": 181}, {"lat": "x", "lon": 0}, {}])
    def test_bad_coordinates_are_422(self, web, point_checker, params):
        assert web.get("/api/public/point", params=params).status_code == 422
        assert point_checker == []

    def test_budget_is_enforced_for_the_whole_server(self, web, point_checker, monkeypatch):
        monkeypatch.setattr(settings, "public_point_checks_per_minute", 2)
        codes = [web.get("/api/public/point", params={"lat": 40 + i, "lon": -100}).status_code for i in range(3)]
        assert codes == [200, 200, 429]
        r = web.get("/api/public/point", params={"lat": 60, "lon": -100})
        assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
        assert len(point_checker) == 2
        # A cached point still answers while the budget is spent.
        assert web.get("/api/public/point", params={"lat": 40, "lon": -100}).status_code == 200

    def test_upstream_error_is_502_without_detail(self, web, monkeypatch):
        import aurora.main as main

        async def boom(lat, lon, **kw):
            raise RuntimeError("secret upstream url http://internal")

        monkeypatch.setattr(main.checker, "check", boom)
        r = web.get("/api/public/point", params={"lat": 1, "lon": 1})
        assert r.status_code == 502 and "internal" not in r.text


class TestBudget:
    def test_minute_and_day_caps(self):
        b = public_api.Budget(lambda: 2, lambda: 3)
        assert b.take(0.0) is None and b.take(1.0) is None
        assert b.take(2.0) == 59              # minute cap: wait until the first call ages out
        assert b.take(61.0) is None           # third of the day
        assert b.take(200.0) == 86_400 - 200 + 1   # day cap
        assert b.take(86_401.0) is None


class TestKpOutlook:
    def test_parse_dicts_and_legacy_rows(self):
        dicts = [
            {"time_tag": "2026-12-09T03:00:00", "kp": 2.0, "observed": "observed", "noaa_scale": None},
            {"time_tag": "2026-12-09T00:00:00", "kp": 0.67, "observed": "observed", "noaa_scale": None},
            {"time_tag": "2026-12-11T00:00:00", "kp": 5.67, "observed": "predicted", "noaa_scale": "G1"},
            {"time_tag": None, "kp": None},
        ]
        steps = kp_outlook._parse_outlook(dicts)
        assert [s.kp for s in steps] == [0.67, 2.0, 5.67]
        assert steps[-1].kind == "predicted" and steps[0].time.tzinfo is not None
        rows = [["time_tag", "kp", "observed", "noaa_scale"], ["2026-12-09 00:00:00", "1.33", "observed", None]]
        (only,) = kp_outlook._parse_outlook(rows)
        assert only.kp == 1.33 and only.time == dt.datetime(2026, 12, 9, tzinfo=dt.timezone.utc)

    async def test_fetch_is_cached(self, monkeypatch):
        monkeypatch.setattr(kp_outlook, "_cache", None)
        hits = []

        def handler(request):
            hits.append(1)
            return httpx.Response(200, json=[{"time_tag": "2026-12-09T00:00:00", "kp": 1.0, "observed": "observed"}])

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            a = await kp_outlook.fetch_kp_outlook(client)
            b = await kp_outlook.fetch_kp_outlook(client)
        assert a == b and len(hits) == 1

    def test_endpoint_trims_old_history(self, web, monkeypatch):
        now = dt.datetime.now(dt.timezone.utc)
        steps = [kp_outlook.KpStep(now - dt.timedelta(days=6), 1.0, "observed"),
                 kp_outlook.KpStep(now - dt.timedelta(hours=3), 4.0, "observed"),
                 kp_outlook.KpStep(now + dt.timedelta(days=1), 5.0, "predicted")]

        async def fake(client):
            return steps

        monkeypatch.setattr(public_api, "fetch_kp_outlook", fake)
        d = web.get("/api/public/kp-outlook").json()
        assert [s["kp"] for s in d["steps"]] == [4.0, 5.0] and d["steps"][1]["kind"] == "predicted"

    def test_endpoint_503_when_noaa_is_down(self, web, monkeypatch):
        async def fake(client):
            raise httpx.ConnectError("down")

        monkeypatch.setattr(public_api, "fetch_kp_outlook", fake)
        assert web.get("/api/public/kp-outlook").status_code == 503


class TestLocate:
    @pytest.fixture
    def geocoder(self, web, monkeypatch):
        asked = []

        def fake(query):
            asked.append(query)
            if "nowhere" in query:
                raise ValueError("Could not geocode")
            return (64.84, -147.72)

        monkeypatch.setattr(public_api, "geocode", fake)
        return asked

    def test_coordinates_need_no_geocoder(self, web, geocoder):
        assert web.get("/api/public/locate", params={"q": " 41.7, -111.8 "}).json() == {
            "query": "41.7, -111.8", "lat": 41.7, "lon": -111.8}
        assert web.get("/api/public/locate", params={"q": "95, 0"}).status_code == 422
        assert geocoder == []

    def test_place_name_is_normalised_and_cached(self, web, geocoder):
        r = web.get("/api/public/locate", params={"q": "  Fairbanks,   AK "})
        assert r.status_code == 200 and (r.json()["lat"], r.json()["lon"]) == (64.84, -147.72)
        web.get("/api/public/locate", params={"q": "fairbanks, ak"})
        assert geocoder == ["fairbanks, ak"]

    def test_unknown_place_is_404(self, web, geocoder):
        assert web.get("/api/public/locate", params={"q": "nowhere at all"}).status_code == 404

    def test_length_limits(self, web, geocoder):
        assert web.get("/api/public/locate", params={"q": "x"}).status_code == 422
        assert web.get("/api/public/locate", params={"q": "x" * 81}).status_code == 422

    def test_budget(self, web, geocoder, monkeypatch):
        monkeypatch.setattr(settings, "public_geocodes_per_minute", 1)
        assert web.get("/api/public/locate", params={"q": "tromso"}).status_code == 200
        assert web.get("/api/public/locate", params={"q": "yellowknife"}).status_code == 429
        assert geocoder == ["tromso"]


# ── The page ──────────────────────────────────────────────────────────────────

class TestPage:
    def test_dashboard_and_assets(self, web):
        r = web.get("/")
        assert r.status_code == 200 and "text/html" in r.headers["content-type"]
        assert 'id="map"' in r.text and "leaflet@1.9.4" in r.text and "integrity=" in r.text
        assert "/static/app.js" in r.text
        for path in ("/static/app.js", "/static/style.css", "/static/admin.js"):
            assert web.get(path).status_code == 200

    def test_page_scripts_never_use_innerhtml(self, web):
        """Untrusted text (inReach messages, place names) must go in via textContent."""
        for path in ("/static/app.js", "/static/admin.js"):
            js = web.get(path).text
            assert "innerHTML" not in js and "document.write" not in js


# ── No subscriber data in anything public ─────────────────────────────────────

def _keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _keys(v)


class TestPublicLeaksNothing:
    PATHS = ["/", "/static/app.js", "/static/style.css", "/static/admin.js",
             "/api/public/conditions", "/api/public/grid", "/api/public/oval",
             "/api/public/kp-outlook", "/api/public/point?lat=41.7&lon=-111.8",
             "/api/public/locate?q=41.7,-111.8"]

    def test_no_recipient_token_or_address_in_any_public_response(self, web, seeded, point_checker, monkeypatch):
        async def outlook(client):
            return [kp_outlook.KpStep(dt.datetime.now(dt.timezone.utc), 3.0, "observed")]

        monkeypatch.setattr(public_api, "fetch_kp_outlook", outlook)
        for path in self.PATHS:
            r = web.get(path)
            assert r.status_code == 200, (path, r.text)
            for secret in SECRETS + ("Logan, UT", "Bozeman", "BWCA"):
                assert secret not in r.text, (path, secret)

    def test_public_json_has_no_subscriber_fields(self, web, seeded, point_checker):
        banned = {"recipient", "phone", "email", "token", "conversation_key", "sender", "address", "subscriptions"}
        for path in [p for p in self.PATHS if p.startswith("/api/public/") and "kp-outlook" not in p]:
            assert not banned & set(_keys(web.get(path).json())), path

    def test_public_module_never_touches_the_database(self):
        """The structural guarantee behind the two tests above."""
        import inspect

        for module in (public_api, grid, kp_outlook):
            src = inspect.getsource(module)
            assert "aurora.db" not in src and "get_db" not in src and "Session" not in src, module.__name__

    def test_public_schema_has_no_subscriber_fields(self, web):
        schema = web.get("/openapi.json").json()
        names = set()
        for path, item in schema["paths"].items():
            if path.startswith("/api/public/"):
                names |= {m.group(1) for m in __import__("re").finditer(r'#/components/schemas/(\w+)', json.dumps(item))}
        assert names
        for name in names - {"HTTPValidationError"}:
            props = set(schema["components"]["schemas"][name].get("properties", {}))
            assert not props & {"recipient", "phone", "email", "token", "address"}, name


# ── Admin ─────────────────────────────────────────────────────────────────────

ADMIN_PATHS = ["/admin", "/api/admin/overview"]


class TestAdminDisabled:
    @pytest.mark.parametrize("path", ADMIN_PATHS)
    def test_404_when_not_configured_even_with_credentials(self, web, seeded, path):
        assert settings.admin_password == ""
        assert web.get(path).status_code == 404
        assert web.get(path, auth=("admin", "")).status_code == 404
        assert web.get(path, auth=("admin", ADMIN_PW)).status_code == 404


class TestAdminAuth:
    @pytest.fixture(autouse=True)
    def _enable(self, monkeypatch):
        monkeypatch.setattr(settings, "admin_password", ADMIN_PW)

    @pytest.mark.parametrize("path", ADMIN_PATHS)
    def test_rejects_unauthenticated(self, web, seeded, path):
        r = web.get(path)
        assert r.status_code == 401
        assert r.headers["www-authenticate"].startswith("Basic")
        for secret in SECRETS:
            assert secret not in r.text

    @pytest.mark.parametrize("auth", [("admin", "wrong password here"), ("root", ADMIN_PW), ("admin", ""),
                                      ("", ""), ("admin", ADMIN_PW + "x"), ("admin", "pässwörd")])
    @pytest.mark.parametrize("path", ADMIN_PATHS)
    def test_rejects_wrong_credentials(self, web, seeded, path, auth):
        assert web.get(path, auth=auth).status_code == 401

    def test_rejects_other_auth_schemes(self, web, seeded):
        r = web.get("/api/admin/overview", headers={"Authorization": f"Bearer {ADMIN_PW}"})
        assert r.status_code == 401

    def test_page_loads_with_credentials(self, web):
        r = web.get("/admin", auth=("admin", ADMIN_PW))
        assert r.status_code == 200 and "/static/admin.js" in r.text
        assert r.headers["cache-control"] == "no-store"

    def test_custom_admin_user(self, web, monkeypatch):
        monkeypatch.setattr(settings, "admin_user", "james")
        assert web.get("/admin", auth=("admin", ADMIN_PW)).status_code == 401
        assert web.get("/admin", auth=("james", ADMIN_PW)).status_code == 200

    def test_overview_masks_recipients_and_tokens(self, web, seeded):
        r = web.get("/api/admin/overview", auth=("admin", ADMIN_PW))
        assert r.status_code == 200, r.text
        assert r.headers["cache-control"] == "no-store"
        for secret in (PHONE, PHONE[-10:], EMAIL, "private.person", INREACH_KEY, INREACH_TOKEN,
                       PENDING_KEY, PENDING_TOKEN, "newdevice@example.com", "paired@example.com"):
            assert secret not in r.text, secret
        d = r.json()
        masked = {s["channel"]: s["recipient_masked"] for s in d["subscriptions"]}
        assert masked == {"sms": "...4567", "email": "p...@example.com", "inreach": "...CRET"}
        assert not {"recipient", "phone", "token", "latest_token", "conversation_key"} & set(_keys(d))

    def test_overview_content(self, web, seeded):
        d = web.get("/api/admin/overview", auth=("admin", ADMIN_PW)).json()
        assert d["counts"] == {"subscriptions_active": 3, "subscriptions_inactive": 0,
                               "snapshots": 2, "alerts": 1, "observations": 0}
        assert {c["channel"]: c["active_subscriptions"] for c in d["channels"]} == {"sms": 1, "inreach": 1, "email": 1}
        assert {c["channel"]: c["sending"] for c in d["channels"]}["inreach"] is False   # collect-only in tests
        # Only the conversation with no active subscription is a pending pairing.
        (pairing,) = d["pairings"]
        assert pairing["conversation_masked"] == "...CRET" and pairing["sender_masked"] == "n...@example.com"
        assert pairing["last_message"].startswith("<script>")   # returned as data; the page uses textContent
        (alert,) = d["recent_alerts"]
        assert alert["address"] == "Logan, UT" and alert["alerted"] is True and alert["visibility_score"] == 44.0
        assert len(d["recent_checks"]) == 2
        assert d["health"]["scheduler_running"] is False and d["health"]["last_check_at"]
        assert d["health"]["calibration"]["active"] is False

    def test_backfilled_snapshots_are_not_counted_as_checks(self, web, seeded):
        seeded.add(AlertLog(visibility_score=90.0, alerted=True, backfilled=True))
        seeded.commit()
        d = web.get("/api/admin/overview", auth=("admin", ADMIN_PW)).json()
        assert d["counts"]["snapshots"] == 2 and len(d["recent_alerts"]) == 1


class TestSettings:
    def test_short_admin_password_is_refused(self):
        with pytest.raises(ValueError, match="at least 12"):
            Settings(_env_file=None, admin_password="short")

    def test_admin_off_by_default(self):
        s = Settings(_env_file=None)
        assert s.admin_enabled is False
        assert Settings(_env_file=None, admin_password=ADMIN_PW).admin_enabled is True

    def test_grid_is_capped(self):
        with pytest.raises(ValueError, match="1000 cells"):
            Settings(_env_file=None, grid_lat_step=0.5, grid_lon_step=0.5)
        with pytest.raises(ValueError):
            Settings(_env_file=None, grid_lat_min=60, grid_lat_max=50)

    def test_default_grid_size(self):
        assert len(grid.GridSpec.from_settings(Settings(_env_file=None)).points()) == 17 * 23

    def test_admin_router_is_guarded_as_a_whole(self):
        """New admin routes inherit the auth check; they can't forget it."""
        assert any(d.dependency is admin.require_admin for d in admin.router.dependencies)
