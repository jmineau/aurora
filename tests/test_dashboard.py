"""
Public dashboard API, the grid behind it, and the admin page.

No network: NOAA and Open-Meteo are replaced by fakes (function-level, or an
httpx.MockTransport for the batched fetchers), and the geocoder is stubbed.
"""

import asyncio
import dataclasses
import datetime as dt
import io
import json
import re
import shutil
import subprocess
import sys
import time

import httpx
import numpy as np
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from PIL import Image

from opennight import geometry, openmeteo
from opennight.calibration.model import Calibration, apply_calibration
from opennight.config import Settings, settings
from opennight.db import AlertLog, InReachConversation, Observation, Subscription
from opennight.factors import kp_outlook, ovation, solar_wind
from opennight.factors.gfs import GfsFields
from opennight.factors.light_pollution import LightPollutionResult
from opennight.factors.moon import fetch_moon
from opennight.factors.ovation import _build_interpolator
from opennight.factors.weather import WeatherResult
from opennight.private import admin, member
from opennight.public import api as public_api
from opennight.public import cameras, comets, common, grid, nearby
from opennight.score import FactorBundle, compute_score, sightline_cloud_cover

NIGHT = dt.datetime(2026, 12, 10, 8, 0, tzinfo=dt.UTC)  # 01:00 MST
DAY = dt.datetime(2026, 12, 10, 20, 0, tzinfo=dt.UTC)  # 13:00 MST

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
    return grid.SpaceWeather(
        interp=make_interp(**kw), observation_time=NIGHT, forecast_time=NIGHT, kp=kp
    )


def make_mlat_sw(
    low_mlat: float,
    high_mlat: float,
    kp: float = 3.0,
    when: dt.datetime = NIGHT,
    prob: float = 80.0,
) -> grid.SpaceWeather:
    """A synthetic OVATION grid with *prob* in a geomagnetic-latitude band."""
    coords = [
        [lon, lat, prob]
        for lon in range(0, 360)
        for lat in range(30, 86)
        if low_mlat
        <= abs(geometry.geomagnetic_latitude(lat, lon if lon < 180 else lon - 360))
        <= high_mlat
    ]
    return grid.SpaceWeather(
        interp=_build_interpolator({"coordinates": coords}),
        observation_time=when,
        forecast_time=when,
        kp=kp,
    )


def make_weather(
    n: int, cloud: float = 0.0, when: dt.datetime = NIGHT
) -> grid.CellWeather:
    # A low deck: opaque, unlike the same cover of cirrus.
    return grid.CellWeather(
        fetched_at=when,
        weather=[WeatherResult(cloud, cloud, 0.0, 0.0, 20.0)] * n,
        aod=[0.05] * n,
        elevation_m=[1500.0] * n,
    )


SPEC = grid.GridSpec(40.0, 50.0, 5.0, -120.0, -100.0, 10.0)  # 2 x 2 cells


@pytest.fixture
def web(api, monkeypatch):
    """The API client with a 2x2 grid and every upstream replaced by a fake."""
    grid.reset_caches()
    public_api.reset_caches()
    for name, value in zip(
        (
            "grid_lat_min",
            "grid_lat_max",
            "grid_lat_step",
            "grid_lon_min",
            "grid_lon_max",
            "grid_lon_step",
        ),
        (
            SPEC.lat_min,
            SPEC.lat_max,
            SPEC.lat_step,
            SPEC.lon_min,
            SPEC.lon_max,
            SPEC.lon_step,
        ),
        strict=True,
    ):
        monkeypatch.setattr(settings, name, value)

    calls = {"sw": 0, "weather": 0, "elevation": 0, "fail": False}

    async def fake_sw(client):
        calls["sw"] += 1
        if calls["fail"]:
            raise httpx.ConnectError("NOAA is down")
        return make_sw()

    async def fake_weather(client, spec):
        calls["weather"] += 1
        return make_weather(len(spec.points()), when=dt.datetime.now(dt.UTC))

    async def fake_elevation(client, points):
        calls["elevation"] += 1
        return [1500.0] * len(points)

    monkeypatch.setattr(grid, "space_weather", fake_sw)
    monkeypatch.setattr(grid, "fetch_cell_weather", fake_weather)
    monkeypatch.setattr(grid, "fetch_elevation", fake_elevation)
    api.calls = calls
    yield api
    grid.reset_caches()
    public_api.reset_caches()


@pytest.fixture
def seeded(memory_db):
    """Subscribers on every channel, a paired and a pending inReach, and a log row."""
    subs = [
        Subscription(
            channel="sms",
            recipient=PHONE,
            address="Logan, UT",
            lat=41.7,
            lon=-111.8,
            threshold=30,
        ),
        Subscription(
            channel="email",
            recipient=EMAIL,
            address="Bozeman, MT",
            lat=45.7,
            lon=-111.0,
            threshold=40,
        ),
        Subscription(
            channel="inreach",
            recipient=INREACH_KEY,
            address="BWCA",
            lat=48.0,
            lon=-91.0,
            threshold=20,
        ),
    ]
    memory_db.add_all(subs)
    memory_db.add_all(
        [
            InReachConversation(
                conversation_key=INREACH_KEY,
                latest_token=INREACH_TOKEN,
                latest_message_guid="guid-1",
                sender="paired@example.com",
            ),
            InReachConversation(
                conversation_key=PENDING_KEY,
                latest_token=PENDING_TOKEN,
                latest_message_guid="guid-2",
                sender="newdevice@example.com",
                last_message="<script>alert(1)</script> pair me",
            ),
        ]
    )
    memory_db.flush()
    memory_db.add(
        AlertLog(
            subscription_id=subs[0].id,
            ovation_prob=60,
            kp_index=6.3,
            cloud_cover=10,
            visibility_score=44.0,
            alerted=True,
        )
    )
    memory_db.add(
        AlertLog(
            subscription_id=subs[1].id,
            ovation_prob=5,
            kp_index=2.0,
            cloud_cover=90,
            visibility_score=0.4,
            alerted=False,
        )
    )
    memory_db.commit()
    return memory_db


SECRETS = (
    PHONE,
    PHONE[-10:],
    EMAIL,
    "private.person",
    INREACH_KEY,
    INREACH_TOKEN,
    PENDING_KEY,
    PENDING_TOKEN,
    "newdevice@example.com",
    "pair me",
)


# ── Pure grid maths ───────────────────────────────────────────────────────────


class TestComputeGrid:
    def _grid(self, when=NIGHT, cloud=0.0, **sw):
        n = len(SPEC.points())
        return grid.compute_grid(
            SPEC,
            make_sw(**sw),
            make_weather(n, cloud, when),
            [3.0] * n,
            when,
        )

    def test_shape_and_ranges(self):
        g = self._grid()
        assert g.lats == [42.5, 47.5] and g.lons == [-115.0, -105.0]
        assert len(g.score) == 2 and all(len(row) == 2 for row in g.score)
        assert all(0 <= v <= 100 for row in g.score for v in row)
        assert not g.calibrated and not g.stale
        assert g.bortle == [[3.0, 3.0], [3.0, 3.0]]
        assert g.elevation == [[1500, 1500], [1500, 1500]] and g.aod == [
            [0.05, 0.05],
            [0.05, 0.05],
        ]
        assert all(0 <= v <= 100 for row in g.moon for v in row)

    def test_dark_clear_storm_scores_and_poleward_cell_scores_more(self):
        g = self._grid()
        assert g.dark[1][0] == 1.0
        # Oval at 55N is above the horizon from 47.5N, dimmed for its low elevation.
        assert 0 < g.aurora[1][0] < 80
        assert g.score[1][0] > 10
        assert g.score[1][0] >= g.score[0][0]

    def test_overcast_is_zero(self):
        assert all(v == 0 for row in self._grid(cloud=100.0).score for v in row)

    def test_overcast_cirrus_is_not_opaque(self):
        """The map scores cloud by layer, like the click readout."""
        n = len(SPEC.points())
        cirrus = make_weather(n)
        cirrus.weather = [WeatherResult(100.0, 0.0, 0.0, 100.0, 20.0)] * n
        g = grid.compute_grid(SPEC, make_sw(), cirrus, [3.0] * n, NIGHT)
        assert 0 < g.score[1][0] < self._grid().score[1][0]
        assert g.cloud[1][0] == 100  # the cloud layer still shows the total

    def test_daylight_is_zero(self):
        g = self._grid(when=DAY)
        assert all(v == 0 for row in g.score for v in row)
        assert all(v == 0 for row in g.dark for v in row)

    def test_no_aurora_is_zero(self):
        assert all(v == 0 for row in self._grid(prob=0.0).score for v in row)

    def test_matches_the_alert_scorer(self):
        """A cell is scored by compute_score itself, not a re-implementation."""
        g = self._grid()
        lat, lon = g.lats[1], g.lons[0]
        height_m = settings.aurora_emission_km * 1000.0
        profile = ovation.sample_poleward_profile(
            make_sw().interp, lat, lon, geometry.sample_distances(height_m)
        )
        visible, _ = geometry.visible_aurora(
            profile, horizon_deg=0.0, height_m=height_m
        )
        bundle = FactorBundle(
            ovation_prob=visible,
            kp_index=6.33,
            cloud_cover=0.0,
            aod=0.05,
            elevation_m=1500.0,
            moon_illumination=fetch_moon(NIGHT, lat, lon).effective_illumination,
            bortle=3.0,
            pwv_mm=20.0,
            horizon_deg=0.0,
            lat=lat,
            lon=lon,
            when=NIGHT,
        )
        assert g.score[1][0] == round(compute_score(bundle, settings).visibility_score)

    def test_cells_poleward_of_oval_see_equatorward_aurora(self):
        """Map cells poleward of the oval see it toward the equator at any latitude (#73)."""
        polar_night = dt.datetime(2026, 12, 15, 22, 0, tzinfo=dt.UTC)
        # Longyearbyen (mlat ~75.2°) with an 80 % band at mlat 64–69.
        sw = make_mlat_sw(64.0, 69.0, kp=3.0, when=polar_night)
        polar_spec = grid.GridSpec(77.22, 79.22, 2.0, 14.65, 16.65, 2.0)
        g = grid.compute_grid(
            polar_spec, sw, make_weather(1, 0.0, polar_night), [2.0], polar_night
        )
        assert g.aurora[0][0] > 30
        assert g.score[0][0] > 10

        # Edmonton (mlat ~60.1°) during a major storm (80 % band at mlat 50–58).
        storm_sw = make_mlat_sw(50.0, 58.0, kp=7.0, when=NIGHT)
        edmonton_spec = grid.GridSpec(52.55, 54.55, 2.0, -114.49, -112.49, 2.0)
        g_storm = grid.compute_grid(
            edmonton_spec, storm_sw, make_weather(1, 0.0, NIGHT), [3.0], NIGHT
        )
        assert g_storm.aurora[0][0] == 80
        assert g_storm.score[0][0] > 40


class TestFineScore:
    """The 28 km score, against the functions that score one place."""

    @pytest.fixture(autouse=True)
    def _dark_ground(self, monkeypatch):
        grid.reset_caches()
        monkeypatch.setattr(
            grid, "fetch_light_pollution", lambda lat, lon: LightPollutionResult(3.0)
        )
        yield
        grid.reset_caches()

    def _gfs(self) -> GfsFields:
        lats, lons = np.arange(40, 50.1, 0.25), np.arange(240, 260.1, 0.25)
        lat = np.repeat(lats[:, None], lons.size, axis=1)
        # Linear, so the cloud toward the pole is known exactly.
        low = 4 * (lat - 40) + 15 * (lons - 245)
        zero = np.zeros_like(lat)
        return GfsFields(
            NIGHT, lats, lons, low, zero, zero, low, zero + 20.0, 100 * (lat - 40)
        )

    def _grid(self, calibration=None):
        n = len(SPEC.points())
        weather = dataclasses.replace(make_weather(n), gfs=self._gfs())
        return grid.compute_grid(
            SPEC, make_sw(), weather, [3.0] * n, NIGHT, calibration
        )

    @pytest.mark.parametrize("calibrated", [False, True])
    def test_a_node_scores_like_a_place(self, calibrated):
        cal = (
            Calibration(0.4, {"ovation": 0.9, "cloud": 1.2}, {}, 1.0, 40, 12)
            if calibrated
            else None
        )
        g = self._grid(cal)
        # A cell centre, where nothing is interpolated between cells.
        lat, lon = 47.5, -115.0
        height_m = settings.aurora_emission_km * 1000.0
        visible, elev = geometry.visible_aurora(
            ovation.sample_poleward_profile(
                make_sw().interp, lat, lon, geometry.sample_distances(height_m)
            ),
            horizon_deg=0.0,
            height_m=height_m,
        )
        plat, plon = geometry.destination_point(
            lat, lon, geometry.geomagnetic_pole_bearing(lat, lon), 60_000.0
        )
        here, there = 30.0, 4 * (plat - 40) + 15 * (plon + 115)
        bundle = FactorBundle(
            ovation_prob=visible,
            kp_index=6.33,
            cloud_cover=sightline_cloud_cover(
                (here, 0.0, 0.0, here), (there, 0.0, 0.0, there), elev
            ),
            aod=0.05,
            elevation_m=750.0,
            moon_illumination=fetch_moon(NIGHT, lat, lon).effective_illumination,
            bortle=3.0,
            pwv_mm=20.0,
            horizon_deg=0.0,
            lat=lat,
            lon=lon,
            when=NIGHT,
        )
        s = compute_score(bundle, settings)
        if cal:
            apply_calibration(s, bundle, cal)
        i, j = g.fine.lats.index(lat), g.fine.lons.index(lon)
        assert s.visibility_score > 3
        assert g.fine.score[i][j] == round(s.visibility_score)
        assert g.fine.aurora[i][j] == round(visible)
        assert g.fine.cloud[i][j] == 30

    def test_covers_the_box_and_each_node_has_its_own_cloud(self):
        fine = self._grid().fine
        assert (fine.lats[0], fine.lats[-1], len(fine.lats)) == (40.0, 50.0, 41)
        assert (fine.lons[0], fine.lons[-1], len(fine.lons)) == (-120.0, -100.0, 81)
        at_115w = [row[fine.lons.index(-115.0)] for row in fine.cloud]
        assert (at_115w[0], at_115w[-1]) == (0, 40)

    def test_a_large_box_keeps_the_cells(self, monkeypatch):
        monkeypatch.setattr(grid, "_FINE_MAX_CELLS", 41 * 81 - 1)
        g = self._grid()
        assert g.fine is None and g.score[1][0] > 0

    def test_a_server_without_the_raster_has_a_value_for_each_cell(self):
        assert grid.cell_bortle(SPEC) == [3.0] * 4

    def test_equatorward_node_uses_overhead_cloud_not_poleward(self):
        """A fine node seeing an equatorward oval ignores cloud 60 km behind it."""
        # Edmonton box (52–55°N, -115 to -112°E) poleward of a 50–58° mlat storm band.
        spec = grid.GridSpec(52.0, 55.0, 1.5, -115.0, -112.0, 1.5)
        sw = make_mlat_sw(50.0, 58.0, kp=7.0, when=NIGHT)
        # Clear at/south of 53.0°N, 100 % low stratus strictly north of 53.0°N
        # (so cell centre 52.75°N is clear overhead, while 60 km poleward is overcast).
        lats, lons = np.arange(52.0, 55.1, 0.25), np.arange(245.0, 248.1, 0.25)
        lat_grid = np.repeat(lats[:, None], lons.size, axis=1)
        low = np.where(lat_grid > 53.0, 100.0, 0.0)
        zero = np.zeros_like(lat_grid)
        gfs = GfsFields(
            NIGHT, lats, lons, low, zero, zero, low, zero + 20.0, zero + 700.0
        )
        n = len(spec.points())
        weather = dataclasses.replace(make_weather(n, 0.0, NIGHT), gfs=gfs)
        g = grid.compute_grid(spec, sw, weather, [3.0] * n, NIGHT)

        # Exact cell centre: nothing is interpolated between coarse cells.
        lat, lon = 52.75, -114.25
        i, j = g.fine.lats.index(lat), g.fine.lons.index(lon)
        assert g.fine.cloud[i][j] == 0
        height_m = settings.aurora_emission_km * 1000.0
        pole, eq = ovation.sample_profiles(
            sw.interp, [(lat, lon)], geometry.sample_distances(height_m)
        )[0]
        visible, _, eq_won = geometry.best_visible_aurora(
            pole, eq, horizon_deg=0.0, height_m=height_m
        )
        assert eq_won is True
        bundle = FactorBundle(
            ovation_prob=visible,
            kp_index=7.0,
            cloud_cover=0.0,
            aod=0.05,
            elevation_m=700.0,
            moon_illumination=fetch_moon(NIGHT, lat, lon).effective_illumination,
            bortle=3.0,
            pwv_mm=20.0,
            horizon_deg=0.0,
            lat=lat,
            lon=lon,
            when=NIGHT,
        )
        expected = round(compute_score(bundle, settings).visibility_score)
        assert expected > 40
        assert g.fine.score[i][j] == expected


class TestOvalSummary:
    def test_summary(self):
        assert grid.ovation_summary(make_interp(prob=70.0, from_lat=60)) == (70.0, 60.0)

    def test_quiet_oval_has_no_edge(self):
        assert grid.ovation_summary(make_interp(prob=4.0)) == (4.0, None)


class TestBatchedFetch:
    def _client(self, handler):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def test_elevation(self):
        def handler(request):
            n = len(request.url.params["latitude"].split(","))
            return httpx.Response(
                200, json={"elevation": [None] + [-5.0] * (n - 2) + [1200.0]}
            )

        async with self._client(handler) as client:
            out = await grid.fetch_elevation(
                client, [(1.0, 1.0), (2.0, 2.0), (3.0, 3.0)]
            )
        assert out == [0.0, 0.0, 1200.0]

    async def test_requests_are_paced_under_the_per_minute_limit(self, monkeypatch):
        """A burst that would pass Open-Meteo's limit waits instead (the alert checks share it)."""
        from opennight import openmeteo

        clock = {"t": 1000.0}
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            clock["t"] += seconds

        monkeypatch.setattr(openmeteo, "COST_PER_MINUTE", 500)
        monkeypatch.setattr(openmeteo.time, "monotonic", lambda: clock["t"])
        monkeypatch.setattr(openmeteo.asyncio, "sleep", fake_sleep)
        for _ in range(5):
            await openmeteo.pace("api.open-meteo.com", 100)
        assert sleeps == []  # 500 fits in the minute
        await openmeteo.pace("air-quality-api.open-meteo.com", 100)
        assert sleeps == []  # hosts are counted separately
        await openmeteo.pace("api.open-meteo.com", 100)
        assert (
            len(sleeps) == 1 and 59 < sleeps[0] <= 61
        )  # the sixth hundred waits a minute

    def test_the_real_limit_leaves_headroom(self):
        import inspect

        from opennight import openmeteo

        # conftest lifts the cap for tests, so read the shipped value from the source.
        assert (
            int(
                re.search(
                    r"^COST_PER_MINUTE = (\d+)", inspect.getsource(openmeteo), re.M
                ).group(1)
            )
            < 600
        )


# ── Public endpoints ──────────────────────────────────────────────────────────


class TestConditions:
    def test_ok(self, web):
        r = web.get("/api/public/conditions")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["kp"] == {"value": 6.33, "level": "G2 moderate storm"}
        assert (
            d["ovation"]["north_edge_lat"] == 55.0
            and d["ovation"]["north_max_pct"] == 80.0
        )
        assert d["calibration"] == {
            "active": False,
            "n_samples": None,
            "n_positive": None,
            "trained_at": None,
        }
        assert "max-age" in r.headers["cache-control"]

    def test_says_whether_the_member_page_is_here(self, web, monkeypatch):
        """
        "My sky" shows only at the PUBLIC_BASE_URL address, on every page.

        Under another name the host may not publish /account.
        """

        def member_page(host: str) -> bool:
            r = web.get("/api/public/pages", headers={"Host": host})
            return r.json()["member"]

        assert member_page("aurora.example.net") is False  # the page is off
        monkeypatch.setattr(settings, "public_base_url", "https://aurora.example.net")
        assert member_page("aurora.example.net") is True
        assert member_page("AURORA.example.net") is True
        assert member_page("public.example.org") is False
        assert 'id="member-link" href="/account" hidden' in web.get("/").text

    @pytest.mark.parametrize("name", ["dashboard", "meteors", "sky", "comets"])
    def test_a_place_is_kept_for_the_other_pages(self, web, name):
        js = web.get(f"/static/{name}.js").text
        assert js.count("lastPlace.set(lat, lon, ") == 1
        assert js.count("lastPlace.get()") >= 1 and js.count("lastPlace.label(") == 1

    def test_the_cloud_tiles_are_allowed_by_the_page(self, web):
        host = "https://geo.weather.gc.ca"
        assert host in web.get("/static/dashboard.js").text
        assert host in web.get("/").headers["content-security-policy"]

    @pytest.mark.parametrize("name", ["dashboard", "meteors", "sky", "comets"])
    def test_a_slow_lookup_does_not_replace_a_newer_place(self, web, name):
        """Found or failed, a name search and a location each check that nothing newer was asked for."""
        js = web.get(f"/static/{name}.js").text
        assert js.count("    choice++;\n") == 1  # whatever else picks a place
        assert js.count("var mine = ++choice;") == 2
        assert js.count("if (mine !== choice) return;") == 4

    def test_every_logo_a_page_names_is_there(self):
        """A missing one leaves a gap in the menu and no error."""
        named = set()
        for page in [
            *common.STATIC_DIR.glob("*.html"),
            common.STATIC_DIR / "style.css",
        ]:
            named |= set(re.findall(r"logo\w*\.svg", page.read_text()))
        assert named == {p.name for p in common.STATIC_DIR.glob("logo*.svg")}
        assert len(named) == 7

    def test_every_page_has_the_main_logo_in_its_tab(self):
        """The topic's own logo is in the corner and the menu only."""
        for page in common.STATIC_DIR.glob("*.html"):
            icons = re.findall(r'<link rel="icon" href="([^"]+)">', page.read_text())
            assert icons == ["/static/logo.svg"], page.name

    def test_every_page_has_the_same_links(self, web, monkeypatch):
        """Each link is hidden until nav.js knows that its page is there for this visitor."""
        links = {"/": "Aurora", "/meteors": "Meteors", "/sky": "Sky chart"}
        always = tuple(links)  # pages every server has
        links |= {"/comets": "Comets"}  # only while one is bright, or for the admin
        links |= {"/gallery": "Gallery", "/account": "My sky", "/admin": "Admin"}
        for name, current in (
            ("index", "Aurora"),
            ("meteors", "Meteors"),
            ("sky", "Sky chart"),
            ("comets", "Comets"),
            ("gallery", "Gallery"),
            ("account", "My sky"),
            ("observations", "My sky"),
            ("admin", "Admin"),
        ):
            html = (common.STATIC_DIR / f"{name}.html").read_text()
            nav = html[html.index('<nav class="tabs"') : html.index("</nav>")]
            found = re.findall(
                r'<a (?:id="\w+-link" )?href="([^"]+)"([^>]*)>([^<]+)<', nav
            )
            assert {href: text for href, _, text in found} == links, name
            for href, rest, text in found:
                shown = ' aria-current="page"' if text == current else " hidden"
                assert rest == ("" if href in always and text != current else shown), (
                    name
                )
            assert html.index("/static/nav.js") < html.index(
                f"/static/{'dashboard' if name == 'index' else name}.js"
            )
        monkeypatch.setattr(settings, "photo_dir", "")
        assert web.get("/api/public/pages").json()["gallery"] is False
        monkeypatch.setattr(settings, "photo_dir", "/photos")
        assert web.get("/api/public/pages").json()["gallery"] is True

    def test_upstream_down_is_503(self, web):
        web.calls["fail"] = True
        r = web.get("/api/public/conditions")
        assert r.status_code == 503 and "NOAA is down" not in r.text
        # The header's links do not go away with it.
        assert web.get("/api/public/pages").status_code == 200
        assert "/api/public/pages" in web.get("/static/nav.js").text

    @pytest.mark.parametrize(
        "kp,level",
        [
            (0.3, "quiet"),
            (3.0, "unsettled"),
            (4.7, "active"),
            (5.0, "G1 minor storm"),
            (7.3, "G3 strong storm"),
            (9.0, "G5 extreme storm"),
        ],
    )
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
        assert d["stale"] is False

        again = web.get("/api/public/grid").json()
        assert again["computed_at"] == d["computed_at"]
        assert web.calls == {"sw": 1, "weather": 1, "elevation": 0, "fail": False}

    def test_is_compressed_only_for_who_can_read_it(self, web):
        packed = web.get("/api/public/grid", headers={"Accept-Encoding": "gzip"})
        plain = web.get("/api/public/grid", headers={"Accept-Encoding": "identity"})
        assert packed.headers["content-encoding"] == "gzip"
        assert "content-encoding" not in plain.headers
        assert packed.json() == plain.json()
        assert "max-age=60" in packed.headers["cache-control"]

    def test_the_answer_is_written_once_for_a_grid(self, web, monkeypatch):
        written = []
        write = public_api._grid_bodies
        monkeypatch.setattr(
            public_api, "_grid_bodies", lambda *a: written.append(a) or write(*a)
        )
        first = web.get("/api/public/grid")
        assert web.get("/api/public/grid").content == first.content
        assert len(written) == 1

    def test_upstream_down_with_nothing_cached_is_503(self, web):
        web.calls["fail"] = True
        r = web.get("/api/public/grid")
        assert r.status_code == 503 and "NOAA is down" not in r.text
        # ...and the outage is not retried on the very next request.
        web.get("/api/public/grid")
        assert web.calls["sw"] == 1

    def test_upstream_down_serves_the_old_grid_as_stale(self, web, monkeypatch):
        first = web.get("/api/public/grid").json()
        monkeypatch.setattr(grid, "GRID_TTL_S", 0)
        web.calls["fail"] = True
        r = web.get("/api/public/grid")
        assert r.status_code == 200
        assert (
            r.json()["stale"] is True
            and r.json()["computed_at"] == first["computed_at"]
        )

    def test_slow_first_build_answers_warming_up_then_serves(self, web, monkeypatch):
        import asyncio

        gate = asyncio.Event()

        async def slow_weather(client, spec):
            await gate.wait()
            return make_weather(len(spec.points()), when=dt.datetime.now(dt.UTC))

        monkeypatch.setattr(grid, "fetch_cell_weather", slow_weather)
        monkeypatch.setattr(grid, "_WAIT_COLD_S", 0.05)
        r = web.get("/api/public/grid")
        assert r.status_code == 503 and r.headers["retry-after"] == "15"
        assert "being prepared" in r.json()["detail"]
        # A second visitor joins the same build instead of starting another.
        assert web.get("/api/public/grid").status_code == 503
        assert web.calls["sw"] == 1
        monkeypatch.setattr(grid, "_WAIT_COLD_S", 5.0)
        web.portal.call(gate.set)
        assert web.get("/api/public/grid").status_code == 200
        assert web.calls["sw"] == 1

    def test_an_old_grid_says_that_a_new_one_is_being_built(self, web, monkeypatch):
        """The first visitor after a quiet night must not take last evening's map as now."""
        import asyncio

        first = web.get("/api/public/grid").json()
        assert first["updating"] is False
        gate = asyncio.Event()

        async def slow_weather(client, spec):
            await gate.wait()
            return make_weather(len(spec.points()), when=dt.datetime.now(dt.UTC))

        monkeypatch.setattr(grid, "fetch_cell_weather", slow_weather)
        monkeypatch.setattr(grid, "GRID_TTL_S", 0)
        monkeypatch.setattr(grid, "_WAIT_REFRESH_S", 0.05)
        r = web.get("/api/public/grid")
        assert r.json()["computed_at"] == first["computed_at"]
        assert r.json()["updating"] is True and r.json()["stale"] is False
        assert r.headers["cache-control"] == "no-store"
        monkeypatch.setattr(grid, "_WAIT_REFRESH_S", 5.0)
        web.portal.call(gate.set)
        r = web.get("/api/public/grid")
        assert r.json()["computed_at"] > first["computed_at"]
        assert r.json()["updating"] is False
        assert "max-age" in r.headers["cache-control"]

    def test_the_map_of_the_last_run_stands_in_after_a_restart(self, web, monkeypatch):
        """A restart must not blank the map for the minutes its first build takes."""
        import asyncio

        first = web.get("/api/public/grid").json()
        web.__exit__(None, None, None)  # the server stops...
        grid.reset_caches()
        public_api.reset_caches()
        gate = asyncio.Event()

        async def slow_weather(client, spec):
            await gate.wait()
            return make_weather(len(spec.points()), when=dt.datetime.now(dt.UTC))

        monkeypatch.setattr(grid, "fetch_cell_weather", slow_weather)
        monkeypatch.setattr(grid, "_WAIT_REFRESH_S", 0.05)
        web.__enter__()  # ...and starts again
        r = web.get("/api/public/grid")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert r.json() == first | {"updating": True}
        # It is minutes old, and still this run builds its own at once.
        assert web.calls["weather"] == 1 and web.calls["sw"] == 2
        monkeypatch.setattr(grid, "_WAIT_REFRESH_S", 5.0)
        web.portal.call(gate.set)
        r = web.get("/api/public/grid")
        assert r.json()["computed_at"] > first["computed_at"]
        assert r.json()["updating"] is False
        # From here on it is a map like any other: kept by caches, not built again.
        again = web.get("/api/public/grid")
        assert again.json() == r.json() and "max-age" in again.headers["cache-control"]
        assert web.calls["sw"] == 2

    def test_a_kept_map_this_server_cannot_use_is_not_shown(self, web):
        web.get("/api/public/grid")
        grid.keep()
        kept = json.loads(grid._KEPT_PATH.read_text())
        old = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)).isoformat()
        for text in (
            json.dumps(kept | {"computed_at": old}),  # the cloud of hours ago
            json.dumps(
                kept | {"spec": kept["spec"] | {"lat_step": 1.0}}
            ),  # another box
            json.dumps(
                {k: v for k, v in kept.items() if k != "moon"}
            ),  # an older version
            json.dumps(kept | {"new_layer": []}),  # a newer one
            json.dumps(kept)[:-20],  # cut off while it was written
            "[]",
            None,  # no file
        ):
            grid.reset_caches()
            if text is None:
                grid._KEPT_PATH.unlink()
            else:
                grid._KEPT_PATH.write_text(text)
            grid.restore()
            assert grid._grid_cache is None, text and text[:60]
        grid._KEPT_PATH.write_text(json.dumps(kept))
        grid.restore()
        assert grid._grid_cache is not None and grid._restored

    def test_a_kept_map_comes_back_as_it_was_built(self, web):
        """With the fine layer the live map has, type for type."""
        web.get("/api/public/grid")
        built = dataclasses.replace(
            grid._grid_cache,
            fine=grid.FineScore(
                lats=[42.5, 42.75],
                lons=[-115.0],
                score=[[7], [8]],
                aurora=[[20], [21]],
                cloud=[[90], [10]],
            ),
        )
        grid._grid_cache = built
        grid.keep()
        grid.reset_caches()
        grid.restore()
        assert grid._grid_cache == built and grid._grid_cache is not built

    def test_cloud_of_an_earlier_hour_is_marked_stale(self, web, monkeypatch):
        """NOAA is down and the map was made with the last file."""

        async def old_weather(client, spec):
            then = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)
            return make_weather(len(spec.points()), when=then)

        monkeypatch.setattr(grid, "fetch_cell_weather", old_weather)
        assert web.get("/api/public/grid").json()["stale"] is True

    def test_oval_is_drawn_once_per_ovation_download(self, web, monkeypatch):
        async def space_weather(client):
            return sw

        monkeypatch.setattr(grid, "space_weather", space_weather)
        public_api._oval_png.cache_clear()
        sw = make_sw()
        first = web.get("/api/public/oval.png")
        assert first.headers["content-type"] == "image/png"
        assert web.get("/api/public/oval.png").content == first.content
        assert public_api._oval_png.cache_info().misses == 1

        sw = make_sw(prob=20.0)  # the next download
        assert web.get("/api/public/oval.png").content != first.content

    def test_oval_is_drawn_where_it_is(self):
        """A patch at 235-255 E, 50-60 N, and one across Greenwich, on a map from 180 W."""
        interp = _build_interpolator(
            {
                "coordinates": [
                    [lon % 360, lat, prob]
                    for west, east, prob in ((235, 255, 40), (-10, 10, 80))
                    for lon in range(west, east + 1)
                    for lat in range(50, 61)
                ]
                + [[100, 0, 1]]  # too little to show
            }
        )
        img = Image.open(io.BytesIO(public_api._oval_png(interp))).convert("RGBA")
        assert img.size[0] == 720
        y_max = np.arcsinh(np.tan(np.radians(85.0)))

        def at(lat, lon):
            y = np.arcsinh(np.tan(np.radians(lat))) / y_max
            return img.getpixel((int((lon + 180) * 2), int((1 - y) / 2 * img.size[1])))

        west, greenwich = at(55, -115), at(55, 0)
        assert west[:3] == greenwich[:3] == (0x4A, 0xDE, 0x80)
        assert greenwich[3] > west[3] > 100
        for lat in (51, 59):
            for lon in (-124, -106):
                assert at(lat, lon)[3] == west[3]
        for lat, lon in ((48, -115), (62, -115), (55, -127), (55, -103), (0, 100)):
            assert at(lat, lon)[3] == 0


class FakeResult:
    def __init__(self, lat, lon, dark=1.0):
        self.lat, self.lon, self.dark = lat, lon, dark

    def to_dict(self):
        return {
            "lat": self.lat,
            "lon": self.lon,
            "visibility_score": 37.2,
            "calibrated": False,
            "kp_index": 6.3,
            "ovation_probability": 80.0,
            "aurora_elevation_deg": 4.2,
            "aurora_equatorward": True,
            "cloud_cover_pct": 60.0,
            "cloud_poleward_pct": 70.0,
            "aod_550nm": 0.05,
            "moon_effective": 0.1,
            "bortle": 3.0,
            "elevation_m": 1400.0,
            "horizon_deg": 2.0,
            "forecast_time": NIGHT.isoformat(),
            "checked_at": NIGHT.isoformat(),
            "factors": {
                "dark": self.dark,
                "ovation": 0.8,
                "kp": 1.0,
                "cloud": 0.3,
                "aod": 0.9,
                "elev": 0.8,
                "moon": 0.92,
                "lp": 0.78,
                "pwv": 0.61,
                "horiz": 0.9,
            },
            "private_extra": "must not pass through",
        }


@pytest.fixture
def point_checker(web, monkeypatch):
    import opennight.main as main

    seen = []

    async def check(lat, lon, **kw):
        seen.append((lat, lon))
        return FakeResult(lat, lon)

    monkeypatch.setattr(main.app.state.checker, "check", check)
    return seen


class TestPoint:
    def test_rounds_caches_and_types(self, web, point_checker):
        r = web.get("/api/public/point", params={"lat": 41.7449, "lon": -111.8338})
        assert r.status_code == 200, r.text
        d = r.json()
        assert (d["lat"], d["lon"]) == (41.7, -111.8)
        assert d["visibility_score"] == 37.2 and d["limiting_factor"] == "cloud"
        # Which side to look, and the place's zone for the time of the check.
        assert d["aurora_equatorward"] is True and d["timezone"] == "America/Denver"
        js = web.get("/static/dashboard.js").text
        assert '(p.aurora_equatorward ? "equator." : "pole.")' in js
        assert '(p.aurora_equatorward ? "" : " / "' in js  # no poleward cloud then
        assert "clock(p.checked_at, p.timezone)" in js
        assert "private_extra" not in d
        web.get(
            "/api/public/point", params={"lat": 41.71, "lon": -111.79}
        )  # same 0.1° cell
        assert point_checker == [(41.7, -111.8)]

    def test_cameras_are_the_near_ones_in_the_dark(
        self, web, point_checker, monkeypatch
    ):
        night = dt.datetime(2026, 12, 31, 7, tzinfo=dt.UTC)

        def names(lat, lon, when):
            return [c.name for c, _ in cameras.dark_cameras(lat, lon, when)]

        # Salt Lake City: Fairbanks and Maine are over 3,000 km away.
        assert names(40.8, -111.9, night) == [
            "Churchill, Canada",
            "Yellowknife, Canada",
        ]
        assert names(40.8, -111.9, night.replace(hour=19)) == []  # day there
        assert names(51.5, 0.0, night) == []  # too far from all
        # Churchill has all four in reach: the nearest three.
        assert names(58.7, -93.8, night)[0] == "Churchill, Canada"
        assert len(names(58.7, -93.8, night)) == 3
        hut = cameras.Camera("Hut", 41.0, -111.0, "https://hut.test/")
        monkeypatch.setattr(public_api, "dark_cameras", lambda *a: [(hut, 12)])
        d = web.get("/api/public/point", params={"lat": 41.7, "lon": -111.8}).json()
        assert d["cameras"] == [{"name": "Hut", "url": "https://hut.test/", "km": 12}]

    def test_daylight_is_the_limiting_factor(self):
        assert public_api.limiting_factor({"dark": 0.0, "cloud": 0.1}) == "daylight"

    @pytest.mark.parametrize(
        "params",
        [{"lat": 91, "lon": 0}, {"lat": 0, "lon": 181}, {"lat": "x", "lon": 0}, {}],
    )
    def test_bad_coordinates_are_422(self, web, point_checker, params):
        assert web.get("/api/public/point", params=params).status_code == 422
        assert point_checker == []

    def test_budget_is_enforced_for_the_whole_server(
        self, web, point_checker, monkeypatch
    ):
        monkeypatch.setattr(public_api._point_budget, "per_minute", 2)
        codes = [
            web.get(
                "/api/public/point", params={"lat": 40 + i, "lon": -100}
            ).status_code
            for i in range(3)
        ]
        assert codes == [200, 200, 429]
        r = web.get("/api/public/point", params={"lat": 60, "lon": -100})
        assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
        assert len(point_checker) == 2
        # A cached point still answers while the budget is spent.
        assert (
            web.get("/api/public/point", params={"lat": 40, "lon": -100}).status_code
            == 200
        )

    @pytest.mark.parametrize("ceiling", ["_SEARCH_CEILING", "_SEARCH_CEILING_HOUR"])
    def test_stops_when_the_server_has_used_its_weather_allowance(
        self, web, point_checker, ceiling
    ):
        """Whatever made the calls: the rest of the day's is for the alerts."""
        params = {"lat": 40, "lon": -100}
        assert web.get("/api/public/point", params=params).status_code == 200
        openmeteo._day.append((time.monotonic(), getattr(public_api, ceiling)))
        for path in ("point", "tonight", "nearby"):
            r = web.get(f"/api/public/{path}", params={"lat": 50, "lon": -100})
            assert r.status_code == 429, path
            assert 0 < int(r.headers["retry-after"]) <= 86_401
        assert len(point_checker) == 1
        # A refused search costs no turn, and a cached point still answers.
        assert len(public_api._point_budget._calls) == 1
        assert web.get("/api/public/point", params=params).status_code == 200

    def test_upstream_error_is_502_without_detail(self, web, monkeypatch):
        import opennight.main as main

        async def boom(lat, lon, **kw):
            raise RuntimeError("secret upstream url http://internal")

        monkeypatch.setattr(main.app.state.checker, "check", boom)
        r = web.get("/api/public/point", params={"lat": 1, "lon": 1})
        assert r.status_code == 502 and "internal" not in r.text


class TestBudget:
    def test_minute_and_day_caps(self):
        b = common.Budget(per_minute=2, per_day=3)
        assert b.take(0.0) is None and b.take(1.0) is None
        assert b.take(2.0) == 59  # minute cap: wait until the first call ages out
        assert b.take(61.0) is None  # third of the day
        assert b.take(200.0) == 86_400 - 200 + 1  # day cap
        assert b.take(86_401.0) is None

    def test_one_visitor_gets_a_part_of_the_day(self):
        b = common.Budget(per_minute=99, per_day=4, per_visitor=2)
        assert b.take(0.0, "a") is None and b.take(10.0, "a") is None
        assert b.take(20.0, "a") == 86_400 - 20 + 1
        assert b.take(20.0, "b") is None  # the refusal took nothing
        assert b.take(30.0) is None  # nobody in particular has no part of their own
        assert b.take(40.0) == 86_400 - 40 + 1  # the day's cap still holds
        assert b.take(86_401.0, "a") is None

    @pytest.mark.parametrize(
        "address, who",
        [
            ("8.8.8.8", "8.8.8.8"),
            ("::ffff:8.8.8.8", "8.8.8.8"),
            ("2600:1700:1:2:3:4:5:6", "2600:1700:1:2::/64"),
            ("2600:1700:1:2::9", "2600:1700:1:2::/64"),
            ("127.0.0.1", None),
            ("172.17.0.1", None),  # the Docker gateway: everyone, behind a proxy
            ("100.101.102.103", None),  # a tailnet
            ("testclient", None),
        ],
    )
    def test_who_a_visitor_is(self, address, who):
        scope = {"type": "http", "client": (address, 1)}
        assert common.visitor(Request(scope)) == who
        assert common.visitor(Request({"type": "http", "client": None})) is None

    @pytest.mark.parametrize(
        "route, budget",
        [
            ("point", "_point_budget"),
            ("tonight", "_point_budget"),
            ("nearby", "_nearby_budget"),
            ("meteors", "_meteors_budget"),
            ("comets", "_comets_budget"),
            ("locate", "_locate_budget"),
            ("places", "_places_budget"),
        ],
    )
    def test_every_search_counts_its_visitor(self, near, monkeypatch, route, budget):
        """The budget is asked with the visitor's address; what it answers is tested above."""
        asked = []

        def take(now=None, who=None):
            asked.append(who)
            return 77

        monkeypatch.setattr(comets, "kept", lambda now: object())
        assert getattr(public_api, budget).per_visitor
        monkeypatch.setattr(getattr(public_api, budget), "take", take)
        someone = TestClient(near.app, client=("8.8.8.8", 1))
        r = someone.get(
            f"/api/public/{route}", params={"lat": 41.0, "lon": -112.0, "q": "logan"}
        )
        assert (r.status_code, r.headers["retry-after"]) == (429, "77")
        assert asked == ["8.8.8.8"]


class TestKpOutlook:
    def test_parse_sorts_and_skips_gaps(self):
        dicts = [
            {
                "time_tag": "2026-12-09T03:00:00",
                "kp": 2.0,
                "observed": "observed",
                "noaa_scale": None,
            },
            {
                "time_tag": "2026-12-09T00:00:00",
                "kp": 0.67,
                "observed": "observed",
                "noaa_scale": None,
            },
            {
                "time_tag": "2026-12-11T00:00:00",
                "kp": 5.67,
                "observed": "predicted",
                "noaa_scale": "G1",
            },
            {"time_tag": None, "kp": None},
        ]
        steps = kp_outlook._parse_outlook(dicts)
        assert [s.kp for s in steps] == [0.67, 2.0, 5.67]
        assert steps[-1].kind == "predicted" and steps[0].time == dt.datetime(
            2026, 12, 9, tzinfo=dt.UTC
        )

    async def test_fetch_is_cached(self, monkeypatch):
        monkeypatch.setattr(kp_outlook, "_cache", None)
        hits = []

        def handler(request):
            hits.append(1)
            return httpx.Response(
                200,
                json=[
                    {
                        "time_tag": "2026-12-09T00:00:00",
                        "kp": 1.0,
                        "observed": "observed",
                    }
                ],
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            a = await kp_outlook.fetch_kp_outlook(client)
            b = await kp_outlook.fetch_kp_outlook(client)
        assert a == b and len(hits) == 1

    @pytest.mark.parametrize(
        "answer",
        [
            httpx.Response(500),
            httpx.Response(200, text='[{"time_tag": "2026-12-'),
            httpx.Response(200, json=[]),
            httpx.Response(200, json=[{"time_tag": None, "kp": None}]),
            httpx.Response(200, text="null"),
        ],
        ids=["error", "truncated", "empty", "no usable entry", "null"],
    )
    async def test_a_failed_refresh_keeps_the_last_outlook_for_hours(
        self, monkeypatch, answer
    ):
        now = dt.datetime.now(dt.UTC)
        held = [kp_outlook.KpStep(now, 4.0, "predicted")]
        asked = []

        def handler(request):
            asked.append(1)
            return answer

        def hold(hours):
            copy = (held, now - dt.timedelta(hours=hours))
            monkeypatch.setattr(kp_outlook, "_cache", copy)
            monkeypatch.setattr(kp_outlook, "_retry_at", None)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            hold(hours=5)
            for _ in range(10):
                assert await kp_outlook.fetch_kp_outlook(client) == held
            # NOAA is left alone for a minute, then asked again.
            assert len(asked) == 1
            monkeypatch.setattr(kp_outlook, "_retry_at", now)
            assert await kp_outlook.fetch_kp_outlook(client) == held
            assert len(asked) == 2

            # Too old, or none: an error, which the pages show as one.
            hold(hours=7)
            for _ in range(2):
                with pytest.raises(RuntimeError, match="No Kp outlook"):
                    await kp_outlook.fetch_kp_outlook(client)
            assert len(asked) == 3
            monkeypatch.setattr(kp_outlook, "_cache", None)
            monkeypatch.setattr(kp_outlook, "_retry_at", now)  # the minute is over
            with pytest.raises((httpx.HTTPError, TypeError, ValueError)):
                await kp_outlook.fetch_kp_outlook(client)

    def test_endpoint_trims_old_history(self, web, monkeypatch):
        now = dt.datetime.now(dt.UTC)
        steps = [
            kp_outlook.KpStep(now - dt.timedelta(days=6), 1.0, "observed"),
            kp_outlook.KpStep(now - dt.timedelta(hours=3), 4.0, "observed"),
            kp_outlook.KpStep(now + dt.timedelta(days=1), 5.0, "predicted"),
        ]

        async def fake(client):
            return steps

        monkeypatch.setattr(public_api, "fetch_kp_outlook", fake)
        d = web.get("/api/public/kp-outlook").json()
        assert [s["kp"] for s in d["steps"]] == [4.0, 5.0] and d["steps"][1][
            "kind"
        ] == "predicted"

    def test_endpoint_503_when_noaa_is_down(self, web, monkeypatch):
        async def fake(client):
            raise httpx.ConnectError("down")

        monkeypatch.setattr(public_api, "fetch_kp_outlook", fake)
        assert web.get("/api/public/kp-outlook").status_code == 503


def _outlook_27_day(first: dt.date, kps: list[int]) -> str:
    rows = "".join(
        f"{first + dt.timedelta(days=i):%Y %b %d}     105           5          {kp}\n"
        for i, kp in enumerate(kps)
    )
    return (
        ":Product: 27-day Space Weather Outlook Table 27DO.txt\n"
        ":Issued: 2026 Dec 28 0739 UTC\n"
        "# Prepared by the US Dept. of Commerce, NOAA, Space Weather Prediction Center\n"
        "#   UTC      Radio Flux   Planetary   Largest\n" + rows
    )


class TestKp27Day:
    @pytest.fixture(autouse=True)
    def _empty_cache(self, monkeypatch):
        monkeypatch.setattr(kp_outlook, "_days_cache", None)

    def test_parses_noaas_table(self):
        got = kp_outlook._parse_days(_outlook_27_day(dt.date(2026, 12, 28), [2, 5]))
        assert got.issued == dt.datetime(2026, 12, 28, 7, 39, tzinfo=dt.UTC)
        assert got.days == [(dt.date(2026, 12, 28), 2), (dt.date(2026, 12, 29), 5)]
        with pytest.raises(ValueError):
            kp_outlook._parse_days("<html>Not Found</html>")

    def test_a_failed_refresh_keeps_the_last_outlook(self, monkeypatch):
        answers = [
            httpx.Response(200, text=_outlook_27_day(dt.date(2026, 12, 28), [2])),
            httpx.Response(503),
        ]
        transport = httpx.MockTransport(lambda request: answers.pop(0))

        async def run():
            async with httpx.AsyncClient(transport=transport) as client:
                first = await kp_outlook.fetch_kp_days(client)
                assert await kp_outlook.fetch_kp_days(client) is first  # cached
                past = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
                monkeypatch.setattr(kp_outlook, "_days_cache", (first, past))
                assert await kp_outlook.fetch_kp_days(client) is first  # NOAA is down
                assert (
                    await kp_outlook.fetch_kp_days(client) is first
                )  # not asked again

        asyncio.run(run())
        assert not answers

    def test_endpoint_leaves_out_days_that_have_passed(self, web, monkeypatch):
        today = dt.datetime.now(dt.UTC).date()
        text = _outlook_27_day(today - dt.timedelta(days=1), [3, 4])

        async def fake(client):
            return kp_outlook._parse_days(text)

        monkeypatch.setattr(public_api, "fetch_kp_days", fake)
        assert web.get("/api/public/kp-27-day").json()["days"] == [
            {"date": today.isoformat(), "kp": 4}
        ]
        text = _outlook_27_day(today - dt.timedelta(days=9), [3])
        assert web.get("/api/public/kp-27-day").status_code == 503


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

    def test_place_name_is_normalised_and_cached(self, web, geocoder):
        r = web.get("/api/public/locate", params={"q": "  Fairbanks,   AK "})
        assert r.status_code == 200 and (r.json()["lat"], r.json()["lon"]) == (
            64.84,
            -147.72,
        )
        web.get("/api/public/locate", params={"q": "fairbanks, ak"})
        assert geocoder == ["fairbanks, ak"]

    def test_unknown_place_is_404(self, web, geocoder):
        assert (
            web.get("/api/public/locate", params={"q": "nowhere at all"}).status_code
            == 404
        )

    def test_length_limits(self, web, geocoder):
        assert web.get("/api/public/locate", params={"q": "x"}).status_code == 422
        assert web.get("/api/public/locate", params={"q": "x" * 81}).status_code == 422

    def test_budget(self, web, geocoder, monkeypatch):
        monkeypatch.setattr(public_api._locate_budget, "per_minute", 1)
        assert web.get("/api/public/locate", params={"q": "tromso"}).status_code == 200
        assert (
            web.get("/api/public/locate", params={"q": "yellowknife"}).status_code
            == 429
        )
        assert geocoder == ["tromso"]


class TestPlaces:
    @pytest.fixture
    def photon(self, web, monkeypatch):
        """Photon's answer to any search, and what was asked."""
        asked = []

        def place(name, county, state, lat, lon):
            about = {"name": name, "county": county, "state": state}
            at = {"type": "Point", "coordinates": [lon, lat]}
            return {
                "properties": {**about, "country": "United States"},
                "geometry": at,
            }

        async def answer(self, request):
            asked.append(request.url)
            if "broken" in str(request.url):
                return httpx.Response(200, json={"message": "sorry"})
            if "down" in str(request.url):
                return httpx.Response(503)
            found = [
                place("Snowville", "Box Elder", "Utah", 41.97, -112.71),
                place("Snowville", "Pulaski", "Virginia", 37.04, -80.56),
                place("Snowville", "Pulaski", "Virginia", 37.03, -80.58),
                place("Snowville", "Wise", "Virginia", 36.9, -82.6),
                place(None, "Cache", "Utah", 1.0, 1.0),
            ]
            return httpx.Response(200, json={"features": found})

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
        return asked

    @pytest.fixture
    def census(self, web, monkeypatch):
        """The Census Bureau's answer to any address, and what was asked."""
        asked = []

        def address(text, lat, lon):
            return {"matchedAddress": text, "coordinates": {"x": lon, "y": lat}}

        async def answer(self, request):
            asked.append(request.url)
            if "broken" in str(request.url):
                return httpx.Response(200, json={"errors": ["sorry"]})
            found = [
                address("100 MAIN ST, SPRINGFIELD, MA, 01151", 42.16, -72.51),
                address("100 MAIN ST, SPRINGFIELD, MA, 01105", 42.09, -72.58),
                # The other side of the road.
                address("100 MAIN ST, SPRINGFIELD, MA, 01105", 42.09, -72.581),
            ]
            return httpx.Response(200, json={"result": {"addressMatches": found}})

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
        return asked

    def test_names_each_town_once_and_keeps_the_answer(self, web, photon):
        """Two towns of one name in a state are told apart by the county."""
        r = web.get("/api/public/places", params={"q": " Snowv  "})
        assert [tuple(p.values()) for p in r.json()["places"]] == [
            ("Snowville, Utah, United States", 41.97, -112.71),
            ("Snowville, Virginia, United States", 37.04, -80.56),
            ("Snowville, Wise, Virginia, United States", 36.9, -82.6),
        ]
        web.get("/api/public/places", params={"q": "snowv"})
        assert len(photon) == 1 and photon[0].params["q"] == "snowv"

    @pytest.mark.parametrize("q", ["broken", "service down"])
    def test_a_failing_service_is_502_and_not_kept(self, web, photon, q):
        for _ in range(2):
            assert web.get("/api/public/places", params={"q": q}).status_code == 502
        assert len(photon) == 2

    def test_length_limits_and_budget(self, web, photon, monkeypatch):
        assert web.get("/api/public/places", params={"q": "sn"}).status_code == 422
        monkeypatch.setattr(public_api._places_budget, "per_minute", 1)
        assert web.get("/api/public/places", params={"q": "sno"}).status_code == 200
        assert web.get("/api/public/places", params={"q": "snow"}).status_code == 429

    def test_us_addresses_are_listed_to_pick_from(self, web, census):
        ask = {"q": " 100 Main St,  Springfield, MA", "address": True}
        r = web.get("/api/public/places", params=ask)
        assert [tuple(p.values()) for p in r.json()["places"]] == [
            ("100 Main ST, Springfield, MA, 01151", 42.16, -72.51),
            ("100 Main ST, Springfield, MA, 01105", 42.09, -72.58),
        ]
        web.get("/api/public/places", params=ask)
        assert [url.params["address"] for url in census] == [
            "100 main st, springfield, ma"
        ]
        assert census[0].host == "geocoding.geo.census.gov"

    def test_the_suggestions_kept_for_a_text_are_not_its_addresses(self, web, census):
        """A page asks for suggestions while the address is typed, so those come first."""
        public_api._places_cache["100 main st", False] = public_api.PlacesOut(places=[])
        r = web.get("/api/public/places", params={"q": "100 Main St", "address": True})
        assert len(r.json()["places"]) == 2

    @pytest.mark.parametrize("q", ["n5000 county road m", "W204N11912 Goldendale Rd"])
    def test_a_rural_house_number_is_one(self, web, census, q):
        web.get("/api/public/places", params={"q": q, "address": True})
        assert len(census) == 1

    @pytest.mark.parametrize(
        "q", ["Butte, MT", "54669", "W7CR+22 Snowville, Utah", "85H9W7CR+22"]
    )
    def test_a_text_without_a_house_number_is_not_sent(self, web, census, q):
        r = web.get("/api/public/places", params={"q": q, "address": True})
        assert r.json() == {"places": []} and census == []

    def test_a_failing_address_search_is_502_and_not_kept(self, web, census):
        for _ in range(2):
            r = web.get("/api/public/places", params={"q": "1 broken", "address": True})
            assert r.status_code == 502
        assert len(census) == 2

    def test_a_page_with_a_place_field_has_the_script(self, web):
        """The script reads its fields as it loads, so it comes after them."""
        for name in sorted(common.STATIC_DIR.glob("*.html")):
            page = name.read_text()
            if "data-places" in page:
                assert page.rindex("data-places") < page.index("/static/places.js")
            else:
                assert "/static/places.js" not in page, name


# ── The page ──────────────────────────────────────────────────────────────────


class TestPage:
    def test_dashboard_and_assets(self, web):
        r = web.get("/")
        assert r.status_code == 200 and "text/html" in r.headers["content-type"]
        assert (
            'id="map"' in r.text
            and "leaflet@1.9.4" in r.text
            and "integrity=" in r.text
        )
        assert "/static/dashboard.js" in r.text
        # Shared photos: the row is hidden until the server says it has some to
        # show, the default is the last 24 hours, and a patch's number goes in
        # as a node (Leaflet would insert a string as HTML).
        assert 'id="photos-row" hidden' in r.text
        assert r.text.index('<option value="1">') < r.text.index('<option value="7">')
        js = web.get("/static/dashboard.js").text
        assert '"/api/public/photos?days=" + $("photos-range").value' in js
        assert 'html: el("span", "", String(group.length))' in js
        # Loaded with everything else every few minutes, and opened by Enter.
        assert js.count("loadPhotos();") == 1 and "loadPhotos();   // on its own" in js
        assert 'if (e.originalEvent.key === "Enter") open();' in js
        # Every pop-up closes from an X at the top and by a click outside it.
        assert r.text.count('<button class="x" aria-label="Close">') == 5
        assert js.count('.addEventListener("click", closeOutside);') == 5
        for path in (
            "/static/dashboard.js",
            "/static/style.css",
            "/static/admin.js",
            "/static/account.js",
        ):
            assert web.get(path).status_code == 200

    def test_every_header_has_the_name_and_its_font_is_ours(self, web):
        """The security policy blocks a font from any other host."""
        brand = "<span>open<b>night</b></span></a>"
        for page in common.STATIC_DIR.glob("*.html"):
            assert page.read_text().count(brand) == 1, page.name
        assert 'src: url(outfit.woff2) format("woff2")' in (
            web.get("/static/style.css").text
        )
        font = web.get("/static/outfit.woff2")
        assert font.status_code == 200 and font.content.startswith(b"wOF2")

    def test_static_files_are_rechecked_after_an_update(self, web):
        """A page must not run its new HTML with the stylesheet from before."""
        r = web.get("/static/style.css")
        assert r.headers["cache-control"] == "no-cache"
        again = web.get(
            "/static/style.css", headers={"If-None-Match": r.headers["etag"]}
        )
        assert again.status_code == 304
        assert again.headers["cache-control"] == "no-cache"

    @pytest.mark.parametrize(
        "name",
        [
            "index.html",
            "meteors.html",
            "comets.html",
            "account.html",
            "observations.html",
            "admin.html",
        ],
    )
    def test_the_pages_have_their_policy_under_static_too(self, web, name):
        r = web.get(f"/static/{name}")
        assert r.status_code == 200
        assert r.headers["content-security-policy"] == common.CONTENT_SECURITY_POLICY
        assert r.headers["x-content-type-options"] == "nosniff"

    def test_csp_and_no_inline_script_or_style(self, web):
        """The policy has no 'unsafe-inline', so the pages must not need it."""
        r = web.get("/")
        csp = r.headers["content-security-policy"]
        assert (
            "default-src 'self'" in csp
            and "unsafe" not in csp
            and "frame-ancestors 'none'" in csp
        )
        for name in (
            "index.html",
            "sky.html",
            "gallery.html",
            "meteors.html",
            "comets.html",
            "admin.html",
            "account.html",
            "observations.html",
        ):
            html = (common.STATIC_DIR / name).read_text()
            assert (
                "<script>" not in html
                and "<style" not in html
                and " style=" not in html
            )
            assert not re.search(r"\son\w+=", html)

    def test_gallery_is_served_like_the_dashboard(self, web):
        r = web.get("/gallery")
        assert r.status_code == 200
        assert r.headers["content-security-policy"] == common.CONTENT_SECURITY_POLICY
        assert '"/api/public/photos?days=0"' in web.get("/static/gallery.js").text
        # Both pages load the script that draws the photos before their own.
        for page, own in ((r.text, "gallery.js"), (web.get("/").text, "dashboard.js")):
            assert page.index("/static/photo_view.js") < page.index(f"/static/{own}")
        assert 'id="gallery-link" href="/gallery" hidden' in web.get("/").text
        # "Show on map" leads to the photo's patch: the two ends of one hash.
        assert '"/#photo=" + p.lat' in web.get("/static/gallery.js").text
        js = web.get("/static/dashboard.js").text
        assert "^#(photo=)?" in js
        # The first grid fits the map to itself unless told that it is placed already.
        assert js.count("state.fitted = true;") == 3
        # A member's own place opens by itself and stays out of the address bar.
        assert "if (!home) {\n      history.replaceState" in js
        assert "mine.nickname || mine.address, true)" in js
        # The dock scrolls inside the phone's sheet, so the sheet's height is what covers the map.
        assert (
            'return aside() ? 0 : $("sheet").offsetHeight || $("dock").offsetHeight;'
            in js
        )

    @pytest.mark.parametrize("path", ["/", "/sky", "/gallery", "/meteors", "/comets"])
    def test_a_shared_link_shows_a_picture_that_exists(self, web, path):
        page = web.get(path).text
        url = page.split('property="og:image" content="')[1].split('"')[0]
        assert url.startswith("https://opennight.app/")  # apps want a full address
        picture = web.get(url.removeprefix("https://opennight.app"))
        assert picture.headers["content-type"] == "image/png"

    def test_page_scripts_never_use_innerhtml(self, web):
        """Untrusted text (inReach messages, place names) must go in via textContent."""
        for path in (
            "/static/dashboard.js",
            "/static/admin.js",
            "/static/account.js",
            "/static/observations.js",
            "/static/photo_view.js",
            "/static/gallery.js",
            "/static/meteors.js",
            "/static/comets.js",
            "/static/sky.js",
            "/static/sky_math.js",
            "/static/places.js",
            "/static/forecast_time.js",
        ):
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
    PATHS = [
        "/",
        "/static/dashboard.js",
        "/static/style.css",
        "/static/admin.js",
        "/api/public/conditions",
        "/api/public/grid",
        "/api/public/kp-outlook",
        "/api/public/point?lat=41.7&lon=-111.8",
    ]

    def test_no_recipient_token_or_address_in_any_public_response(
        self, web, seeded, point_checker, monkeypatch
    ):
        async def outlook(client):
            return [kp_outlook.KpStep(dt.datetime.now(dt.UTC), 3.0, "observed")]

        monkeypatch.setattr(public_api, "fetch_kp_outlook", outlook)
        for path in self.PATHS:
            r = web.get(path)
            assert r.status_code == 200, (path, r.text)
            for secret in SECRETS + ("Logan, UT", "Bozeman", "BWCA"):
                assert secret not in r.text, (path, secret)

    def test_public_json_has_no_subscriber_fields(self, web, seeded, point_checker):
        banned = {
            "recipient",
            "phone",
            "email",
            "token",
            "conversation_key",
            "sender",
            "address",
            "subscriptions",
        }
        for path in [
            p
            for p in self.PATHS
            if p.startswith("/api/public/") and "kp-outlook" not in p
        ]:
            assert not banned & set(_keys(web.get(path).json())), path

    def test_public_modules_never_load_the_database(self):
        """
        The structural guarantee behind the two tests above.

        In a fresh interpreter, because it also covers what the import rule in
        pyproject.toml does not see: a package's ``__init__.py`` runs first.
        """
        code = """
import importlib, pkgutil, sys
import opennight.factors.kp_outlook, opennight.public
names = [m.name for m in pkgutil.iter_modules(opennight.public.__path__)]
assert "api" in names
for name in names:
    importlib.import_module(f"opennight.public.{name}")
assert "opennight.db" not in sys.modules
"""
        subprocess.run([sys.executable, "-c", code], check=True)

    @pytest.mark.usefixtures("as_host")
    def test_public_schema_has_no_subscriber_fields(self, web):
        schema = web.get("/openapi.json").json()
        names = set()
        for path, item in schema["paths"].items():
            if path.startswith("/api/public/"):
                names |= {
                    m.group(1)
                    for m in __import__("re").finditer(
                        r"#/components/schemas/(\w+)", json.dumps(item)
                    )
                }
        assert names
        for name in names - {"HTTPValidationError"}:
            props = set(schema["components"]["schemas"][name].get("properties", {}))
            assert not props & {"recipient", "phone", "email", "token", "address"}, name


# ── Admin ─────────────────────────────────────────────────────────────────────

ADMIN_PATHS = ["/admin", "/api/admin/overview", "/api/admin/calibration"]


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

    @pytest.mark.parametrize(
        "auth",
        [
            ("admin", "wrong password here"),
            ("root", ADMIN_PW),
            ("admin", ""),
            ("", ""),
            ("admin", ADMIN_PW + "x"),
            ("admin", "pässwörd"),
        ],
    )
    @pytest.mark.parametrize("path", ADMIN_PATHS)
    def test_rejects_wrong_credentials(self, web, seeded, path, auth):
        assert web.get(path, auth=auth).status_code == 401

    def test_rejects_other_auth_schemes(self, web, seeded):
        r = web.get(
            "/api/admin/overview", headers={"Authorization": f"Bearer {ADMIN_PW}"}
        )
        assert r.status_code == 401

    def test_page_loads_with_credentials(self, web):
        r = web.get("/admin", auth=("admin", ADMIN_PW))
        assert r.status_code == 200 and "/static/admin.js" in r.text
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["content-security-policy"] == common.CONTENT_SECURITY_POLICY

    def test_overview_shows_recipients_but_no_inreach_ids_or_tokens(self, web, seeded):
        r = web.get("/api/admin/overview", auth=("admin", ADMIN_PW))
        assert r.status_code == 200, r.text
        assert r.headers["cache-control"] == "no-store"
        for secret in (
            INREACH_KEY,
            INREACH_TOKEN,
            PENDING_KEY,
            PENDING_TOKEN,
            "newdevice@example.com",
            "paired@example.com",
        ):
            assert secret not in r.text, secret
        d = r.json()
        # An inReach conversation is a way to message the device: never in full.
        assert {s["channel"]: s["recipient"] for s in d["subscriptions"]} == {
            "sms": PHONE,
            "email": EMAIL,
            "inreach": "...CRET",
        }
        assert not {
            "phone",
            "token",
            "latest_token",
            "conversation_key",
        } & set(_keys(d))

    def test_overview_content(self, web, seeded):
        d = web.get("/api/admin/overview", auth=("admin", ADMIN_PW)).json()
        assert d["counts"] == {
            "subscriptions_active": 3,
            "subscriptions_inactive": 0,
            "snapshots": 2,
            "alerts": 1,
        }
        assert {c["channel"]: c["active_subscriptions"] for c in d["channels"]} == {
            "sms": 1,
            "inreach": 1,
            "email": 1,
            "push": 0,
        }
        # No subscription names push: its row counts the phones it reaches too.
        assert {c["channel"]: c["devices"] for c in d["channels"]} == {
            "sms": None,
            "inreach": None,
            "email": None,
            "push": 0,
        }
        assert {c["channel"]: c["sending"] for c in d["channels"]}[
            "inreach"
        ] is False  # collect-only in tests
        # Only the conversation with no active subscription is a pending pairing.
        (pairing,) = d["pairings"]
        assert (
            pairing["conversation_masked"] == "...CRET"
            and pairing["sender_masked"] == "n...@example.com"
        )
        assert pairing["last_message"].startswith(
            "<script>"
        )  # returned as data; the page uses textContent
        (alert,) = d["recent_alerts"]
        assert (
            alert["address"] == "Logan, UT"
            and alert["alerted"] is True
            and alert["visibility_score"] == 44.0
        )
        assert (
            d["health"]["scheduler_running"] is False and d["health"]["last_check_at"]
        )

    @pytest.mark.parametrize("keys", [True, False])
    def test_overview_names_the_channels_each_place_uses(
        self, web, seeded, monkeypatch, keys
    ):
        from opennight import cycle
        from opennight.db import PushDevice, recipient_for, utcnow

        monkeypatch.setattr(settings, "vapid_private_key", "private" if keys else "")
        for name in ("live", "gone", "none"):
            who = recipient_for(seeded, "email", f"{name}@example.com")
            if name != "none":
                seeded.add(
                    PushDevice(
                        recipient_id=who.id,
                        endpoint=f"https://{name}",
                        p256dh="p",
                        auth="a",
                        gone_at=utcnow() if name == "gone" else None,
                    )
                )
            for email, notify, active in (
                (True, True, True),
                (False, True, True),
                (True, False, True),
                (False, False, True),
                (None, None, True),  # a row may hold NULL: on, as for the cycle
                (False, True, False),
            ):
                seeded.add(
                    Subscription(
                        channel="email",
                        recipient=who.address,
                        recipient_id=who.id,
                        address=f"{name} {email} {notify} {active}",
                        lat=45.0,
                        lon=-111.0,
                        email=email,
                        notify=notify,
                        active=active,
                    )
                )
        seeded.commit()
        # NULL as an old row has it: the ORM turns None into the default.
        seeded.query(Subscription).filter(Subscription.address.contains("None")).update(
            {"email": None, "notify": None}
        )
        seeded.commit()

        d = web.get("/api/admin/overview", auth=("admin", ADMIN_PW)).json()
        uses = {s["address"]: s["uses"] for s in d["subscriptions"]}
        mail, app = ["email"], ["push"]
        assert uses == {
            "Logan, UT": ["sms"],
            "BWCA": ["inreach"],
            "Bozeman, MT": mail,
            "live True True True": mail + app if keys else mail,
            "live False True True": app if keys else mail,
            "live True False True": mail,
            "live False False True": mail,
            "live None None True": mail + app if keys else mail,
            "live False True False": app if keys else mail,
            # Email off means nothing without a device that can be notified.
            **{
                f"{name} {rest}": mail
                for name in ("gone", "none")
                for rest in (
                    "True True True",
                    "False True True",
                    "True False True",
                    "False False True",
                    "None None True",
                    "False True False",
                )
            },
        }
        # The check cycle, which sends the alerts, decides App the same way.
        for s in seeded.query(Subscription):
            assert ("push" in uses[s.address]) == cycle._notifies(seeded, s), s.address
        # Active places only; one that uses both counts in both rows.
        assert {c["channel"]: c["active_subscriptions"] for c in d["channels"]} == {
            "sms": 1,
            "inreach": 1,
            "email": 15 if keys else 16,
            "push": 3 if keys else 0,
        }

    def test_overview_lists_a_failed_send_with_its_reason(self, web, seeded):
        bozeman, bwca = (
            seeded.query(Subscription).filter_by(address=a).one()
            for a in ("Bozeman, MT", "BWCA")
        )
        for sub, status, error in (
            (bozeman, "failed", "SMTP send failed: timed out"),
            (bwca, "collected", None),
        ):
            seeded.add(
                AlertLog(
                    subscription_id=sub.id,
                    visibility_score=50.0,
                    alerted=status != "failed",
                    delivery_status=status,
                    delivery_error=error,
                )
            )
        seeded.commit()
        r = web.get("/api/admin/overview", auth=("admin", ADMIN_PW))
        assert INREACH_KEY not in r.text
        rows = {a["address"]: a for a in r.json()["recent_alerts"]}
        # The snapshot from before the column says nothing of its send.
        assert rows["Logan, UT"]["delivery_status"] is None
        assert rows["Logan, UT"]["recipient"] == PHONE
        failed = rows["Bozeman, MT"]
        assert (failed["alerted"], failed["channel"], failed["recipient"]) == (
            False,
            "email",
            EMAIL,
        )
        assert (failed["delivery_status"], failed["delivery_error"]) == (
            "failed",
            "SMTP send failed: timed out",
        )
        assert rows["BWCA"]["delivery_status"] == "collected"
        assert rows["BWCA"]["recipient"] == "...CRET"

    def test_overview_says_what_became_of_an_alerts_notification(self, web, seeded):
        from opennight.db import PushDevice, recipient_for, utcnow

        bozeman = seeded.query(Subscription).filter_by(address="Bozeman, MT").one()
        who = recipient_for(seeded, "email", EMAIL)
        for endpoint, gone in (("https://a", None), ("https://b", utcnow())):
            seeded.add(
                PushDevice(
                    recipient_id=who.id,
                    endpoint=endpoint,
                    p256dh="p",
                    auth="a",
                    gone_at=gone,
                )
            )
        for score, key, shown, error in (
            (51.0, "key-1", utcnow(), None),
            # The push service took it, the phone has not said it showed it,
            # and the mail did not go.
            (52.0, "key-2", None, "email: SMTP send failed"),
            # The notification failed and the mail went.
            (53.0, None, None, "notification: Chrome on Android: HTTP 410"),
        ):
            seeded.add(
                AlertLog(
                    subscription_id=bozeman.id,
                    visibility_score=score,
                    alerted=True,
                    delivery_status="sent",
                    delivery_error=error,
                    push_key=key,
                    push_shown_at=shown,
                )
            )
        seeded.commit()
        r = web.get("/api/admin/overview", auth=("admin", ADMIN_PW))
        # The key answers an alert without a sign-in: it never leaves the server.
        assert "key-1" not in r.text and "https://a" not in r.text
        rows = {a["visibility_score"]: a for a in r.json()["recent_alerts"]}
        assert [rows[s]["push"] for s in (51.0, 52.0, 53.0, 44.0)] == [
            "shown",
            "sent",
            None,
            None,
        ]
        assert rows[52.0]["delivery_error"] == "email: SMTP send failed"
        assert rows[53.0]["delivery_error"].startswith("notification: ")
        # The push row counts the devices a push service still knows.
        assert {c["channel"]: c["devices"] for c in r.json()["channels"]}["push"] == 1
        # Without its keys it is off, and the page does not call that
        # collect-only: nothing is logged in a notification's place.
        push = next(c for c in r.json()["channels"] if c["channel"] == "push")
        assert push["sending"] is False
        script = web.get("/static/admin.js").text
        assert 'r.channel === "push" ? pill("off", "off")' in script

    def test_calibration_says_what_a_fit_would_change(self, web, seeded, monkeypatch):
        def report(saw, n, cloud, linked=True):
            for _ in range(n):
                snap = AlertLog(  # reconstructed: no score of its own
                    backfilled=True,
                    ovation_prob=60.0,
                    kp_index=6.0,
                    cloud_cover=cloud,
                )
                seeded.add(snap)
                seeded.flush()
                seeded.add(
                    Observation(
                        recipient=EMAIL,
                        observed_at=dt.datetime(2026, 12, 10, 8, 0),
                        saw_aurora=saw,
                        alert_log_id=snap.id if linked else None,
                    )
                )
            seeded.commit()

        def get():
            r = web.get("/api/admin/calibration", auth=("admin", ADMIN_PW))
            assert r.status_code == 200, r.text
            assert r.headers["cache-control"] == "no-store" and EMAIL not in r.text
            return r.json()

        # No labels: the fit is the hand weights, and nothing is claimed about it.
        d = get()
        assert (d["seen"], d["blank"], d["labels"], d["skill"]) == (0, 0, [], None)
        assert d["in_use"]["active"] is False
        for w in d["weights"]:
            hand = getattr(settings, f"weight_{w['factor']}")
            assert w["in_use"] == hand and w["fitted"] == pytest.approx(hand)

        # One kind of label only has no AUC: the answer must still be valid JSON.
        report(True, 12, cloud=5.0)
        report(False, 1, cloud=95.0, linked=False)  # a stray N: no place to look up
        seeded.add(
            Observation(
                recipient=EMAIL,
                observed_at=dt.datetime(2026, 12, 10, 8, 0),
                saw_aurora=True,
                lat=41.9,
                lon=-112.7,
            )
        )
        seeded.commit()
        d = get()
        assert (d["seen"], d["blank"], d["waiting"], d["skill"]) == (12, 0, 1, None)

        report(False, 12, cloud=95.0)
        d = get()
        assert (d["seen"], d["blank"], len(d["labels"])) == (12, 12, 24)
        seen = {x["score"] for x in d["labels"] if x["saw_aurora"]}
        blank = {x["score"] for x in d["labels"] if not x["saw_aurora"]}
        assert 0 <= max(blank) < min(seen) <= 100
        # Cloud alone tells these nights apart.
        assert d["skill"]["brier"] < d["skill"]["brier_of_average"] == 0.25
        assert d["skill"]["roc_auc"] == 1.0
        assert sum(r["count"] for r in d["skill"]["reliability"]) == 24

        # With a fit loaded, its weights are the ones in use, and it gives the scores.
        # A file from before a factor was added has none for it: 0, as in scoring.
        cal = Calibration(
            intercept=0.0,
            coefficients={"cloud": 0.0},
            prior={},
            l2=1.0,
            n_samples=24,
            n_positive=12,
            metrics={},
        )
        monkeypatch.setattr(web.app.state.checker, "calibration", cal)
        d = get()
        assert d["in_use"]["active"] is True
        assert {w["in_use"] for w in d["weights"]} == {0.0}
        assert {x["score"] for x in d["labels"]} == {50.0}

    def test_backfilled_snapshots_are_not_counted_as_checks(self, web, seeded):
        seeded.add(AlertLog(visibility_score=90.0, alerted=True, backfilled=True))
        seeded.commit()
        d = web.get("/api/admin/overview", auth=("admin", ADMIN_PW)).json()
        assert d["counts"]["snapshots"] == 2 and len(d["recent_alerts"]) == 1


# ── Legacy JSON API: admin-only once ADMIN_PASSWORD is set ────────────────────

LEGACY = [
    ("post", "/subscribe"),
    ("delete", f"/unsubscribe/{PHONE}"),
    ("get", f"/subscriptions/{PHONE}"),
    ("get", "/pairings"),
    ("get", "/check?lat=41&lon=-111"),
    ("post", "/report"),
    ("get", "/docs"),
    ("get", "/openapi.json"),
]
OPEN = ["/", "/static/dashboard.js", "/api/public/kp-outlook", "/health"]


class TestLegacyLocked:
    @pytest.fixture(autouse=True)
    def _enable(self, monkeypatch):
        monkeypatch.setattr(settings, "admin_password", ADMIN_PW)

        async def no_outlook(client):
            return []

        monkeypatch.setattr(public_api, "fetch_kp_outlook", no_outlook)

    @pytest.mark.parametrize("method,path", LEGACY)
    def test_needs_admin_credentials(self, web, seeded, method, path):
        for auth in (None, ("admin", "wrong password here")):
            r = web.request(method, path, auth=auth)
            assert r.status_code == 401, path
            for secret in SECRETS:
                assert secret not in r.text

    def test_works_with_credentials(self, web, seeded):
        auth = ("admin", ADMIN_PW)
        assert (
            web.get(f"/subscriptions/{PHONE}", auth=auth).json()[0]["address"]
            == "Logan, UT"
        )
        assert web.get("/pairings", auth=auth).json()[0]["token"] == PENDING_TOKEN
        assert "/subscribe" in web.get("/openapi.json", auth=auth).json()["paths"]
        assert web.get("/docs", auth=auth).status_code == 200

    @pytest.mark.parametrize("path", OPEN)
    def test_public_paths_stay_open(self, web, path):
        assert web.get(path).status_code == 200

    def test_twilio_webhook_stays_open(self, web, monkeypatch):
        from opennight.private import json_api

        monkeypatch.setattr(json_api, "validate_twilio_signature", lambda *a: True)
        assert (
            web.post("/sms/inbound", data={"From": PHONE, "Body": "HELP"}).status_code
            == 200
        )

    def test_health_says_little_to_strangers(self, web):
        assert web.get("/health").json() == {"status": "ok"}
        assert "channels" in web.get("/health", auth=("admin", ADMIN_PW)).json()

    def test_every_route_is_public_admin_or_legacy(self):
        """A new route on the app itself is unguarded: make that a decision, not an accident."""
        import opennight.main as main

        guards = (
            admin.require_admin,
            admin.require_admin_password,
            member.require_member,
        )
        bare = {
            r.path
            for r in main.app.routes
            if getattr(r, "dependant", None) is not None
            and not any(c.call in guards for c in r.dependant.dependencies)
        }
        assert {p for p in bare if not p.startswith("/api/public/")} == {
            "/",
            "/sky",
            "/gallery",
            "/meteors",
            "/comets",
            "/health",
            "/sms/inbound",
            # member.unguarded: the pages hold no data, the code request says
            # only whether alerts go to an address (a few times a day), the sign-in needs the code that was
            # mailed, and the confirm and the undo of an email change need the
            # token that was mailed to the new and to the old address.  The link
            # in an alert email has its token in the path, answers the same for
            # any, and only turns alerts off.
            "/account",
            "/account/observations",
            "/api/member/code",
            "/api/member/signin",
            "/api/member/email/confirm",
            "/api/member/email/undo",
            "/api/member/unsubscribe/{token}",
            # The two routes a notification's one-time key opens: its phone
            # says it was shown, and its member answers that one alert, as a
            # "Y" or "N" by text does.  Both answer the same for any key.
            "/api/member/push/shown",
            "/api/member/push/answer",
            # admin.page: the page holds no data.  It asks for the password
            # itself, unless the admin's member sign-in is a way in.
            "/admin",
        }


class TestLegacyOffWithoutPassword:
    @pytest.mark.parametrize("method,path", LEGACY)
    def test_nothing_opens_it(self, web, seeded, method, path):
        assert settings.admin_password == ""
        for auth in (None, ("admin", ""), ("admin", ADMIN_PW)):
            r = web.request(method, path, auth=auth)
            assert r.status_code == 403, path
            assert r.json() == {
                "detail": "The private API is off until ADMIN_PASSWORD is set on the server."
            }

    def test_the_rest_works(self, web, seeded):
        assert "channels" in web.get("/health").json()


class TestSettings:
    def test_short_admin_password_is_refused(self):
        with pytest.raises(ValueError, match="at least 12"):
            Settings(_env_file=None, admin_password="short")

    def test_admin_off_by_default(self):
        s = Settings(_env_file=None)
        assert s.admin_enabled is False
        assert Settings(_env_file=None, admin_password=ADMIN_PW).admin_enabled is True

    def test_grid_is_capped(self):
        with pytest.raises(ValueError, match="6000 cells"):
            Settings(_env_file=None, grid_lat_step=0.5, grid_lon_step=0.5)
        with pytest.raises(ValueError):
            Settings(_env_file=None, grid_lat_min=60, grid_lat_max=50)

    def test_default_grid_size(self):
        assert (
            len(grid.GridSpec.from_settings(Settings(_env_file=None)).points())
            == 42 * 115
        )

    def test_admin_router_is_guarded_as_a_whole(self):
        """New admin routes inherit the auth check; they can't forget it."""
        assert any(
            d.dependency is admin.require_admin for d in admin.router.dependencies
        )

    def test_member_router_is_guarded_as_a_whole(self):
        assert any(
            d.dependency is member.require_member for d in member.router.dependencies
        )


# ── Nearby (fine grid within a 3 h drive) and the light-pollution overlay ─────


@pytest.fixture
def near(web, monkeypatch):
    """Upstreams for /nearby: a low cloud deck south of 42N, clear north of it."""
    from opennight.factors import terrain

    # No elevation raster unless a test installs one: elevation comes from the (fake) API.
    monkeypatch.setattr(terrain, "_raster", None)
    monkeypatch.setattr(
        terrain, "_RASTER_PATH", terrain._RASTER_PATH.with_name("missing.npy")
    )
    monkeypatch.setattr(terrain, "_horizon", None)
    monkeypatch.setattr(
        terrain, "_HORIZON_PATH", terrain._HORIZON_PATH.with_name("missing.npy")
    )
    web.near_calls = {"weather": 0, "aod": 0}

    async def fake_get(client, url, params, cost):
        lats = [float(v) for v in str(params["latitude"]).split(",")]
        web.near_calls["aod" if "air-quality" in url else "weather"] += len(lats)
        locs = []
        for lat in lats:
            deck = 90.0 if lat < 42.0 else 0.0
            values = {
                "cloud_cover": deck,
                "cloud_cover_low": deck,
                "aerosol_optical_depth": 0.05,
            }
            locs.append(
                {
                    "hourly": {"time": ["2026-01-01T00:00"]}
                    | {n: [values.get(n, 0.0)] for n in params["hourly"].split(",")}
                }
            )
        return httpx.Response(200, json=locs)

    monkeypatch.setattr(openmeteo, "get", fake_get)
    return web


class TestNearby:
    def test_higher_emission_makes_a_distant_oval_visible(self, near, monkeypatch):
        # The synthetic oval starts at 55 N, beyond the 110 km horizon
        # of even the northernmost site.
        params = {"lat": 41.0, "lon": -111.8}
        monkeypatch.setattr(settings, "aurora_emission_km", 110.0)
        low = near.get("/api/public/nearby", params=params).json()["sites"]
        public_api.reset_caches()
        monkeypatch.setattr(settings, "aurora_emission_km", 200.0)
        high = near.get("/api/public/nearby", params=params).json()["sites"]
        assert max(s["aurora"] for s in low) == 0
        assert max(s["aurora"] for s in high) > 0

    def test_high_latitude_sites_see_equatorward_oval(self, near, monkeypatch):
        """Nearby sites poleward of the oval still report equatorward aurora (#73)."""
        sw = make_mlat_sw(64.0, 69.0, kp=3.0, when=NIGHT)

        async def _sw(client):
            return sw

        monkeypatch.setattr(grid, "space_weather", _sw)
        try:
            r = near.get("/api/public/nearby", params={"lat": 78.22, "lon": 15.65})
            assert r.status_code == 200, r.text
            sites = r.json()["sites"]
            assert sites
            assert max(s["aurora"] for s in sites) > 30
        finally:
            nearby.reset_caches()

    def test_fine_grid_with_every_layer_and_drive_times(self, near):
        r = near.get("/api/public/nearby", params={"lat": 41.74, "lon": -111.83})
        assert r.status_code == 200, r.text
        d = r.json()
        assert (d["lat"], d["lon"], d["spacing_km"], d["drive_minutes"]) == (
            41.7,
            -111.8,
            25.0,
            180,
        )
        assert d["timezone"] == "America/Denver"
        sites = d["sites"]
        assert 100 < len(sites) < 200  # ~25 km lattice in a ~170 km radius
        assert max(s["drive_minutes"] for s in sites) <= 180
        for key in (
            "score",
            "aurora",
            "cloud",
            "dark",
            "bortle",
            "moon",
            "aod",
            "elevation",
            "bearing",
        ):
            assert key in sites[0]
        assert {s["cloud"] for s in sites} == {0, 90}
        assert all(s["elevation"] == 1500 for s in sites)
        # One weather coordinate per site, one AOD call, and no database or recipient data.
        assert near.near_calls == {"weather": len(sites), "aod": 1}

    def test_poleward_cloud_comes_from_the_neighbouring_site(self):
        from opennight import lattice
        from opennight.factors.weather import WeatherResult

        points = lattice.lattice_points(41.7, -111.8, 100.0, 25.0)
        overhead = [
            WeatherResult(
                *([90.0, 90.0] if p.lat < 42.0 else [0.0, 0.0]), 0.0, 0.0, 20.0
            )
            for p in points
        ]
        out = nearby._with_poleward(points, overhead)
        edge = next(
            w for p, w in zip(points, out, strict=True) if 41.6 < p.lat < 42.0
        )  # last row under the deck
        assert (
            edge.cloud_cover == 90.0
            and edge.cloud_cover_poleward == 0.0
            and edge.low_cloud_poleward == 0.0
        )
        south = min(zip(points, out, strict=True), key=lambda pw: pw[0].lat)[1]
        assert south.cloud_cover_poleward == 90.0

    def test_cached_then_budgeted(self, near, monkeypatch):
        near.get("/api/public/nearby", params={"lat": 41.7, "lon": -111.8})
        near.get(
            "/api/public/nearby", params={"lat": 41.71, "lon": -111.79}
        )  # same 0.1° cell
        assert near.near_calls["aod"] == 1
        monkeypatch.setattr(public_api._nearby_budget, "per_minute", 1)
        r = near.get("/api/public/nearby", params={"lat": 45.0, "lon": -111.8})
        assert r.status_code == 429 and int(r.headers["retry-after"]) > 0

    def test_searching_an_area_again_is_free_while_its_forecasts_last(
        self, near, monkeypatch
    ):
        budget = common.Budget(per_minute=9, per_day=1)
        monkeypatch.setattr(public_api, "_nearby_budget", budget)

        def search(lat):
            public_api._nearby_cache.clear()  # its ten minutes are over
            params = {"lat": lat, "lon": -111.8}
            return near.get("/api/public/nearby", params=params).status_code

        assert search(41.7) == 200
        calls = dict(near.near_calls)
        assert search(41.7) == 200 and near.near_calls == calls
        assert search(45.0) == 429  # another area costs
        monkeypatch.setattr(public_api._nearby_paid, "ttl_s", 0.0)
        assert search(41.7) == 429

    def test_free_repeats_cannot_pass_the_weather_allowance(self, near, monkeypatch):
        def search(lat):
            public_api._nearby_cache.clear()  # its ten minutes are over
            params = {"lat": lat, "lon": -111.8}
            return near.get("/api/public/nearby", params=params).status_code

        monkeypatch.setattr(
            public_api, "_nearby_budget", common.Budget(per_minute=99, per_day=11)
        )
        lats = [30.0 + i for i in range(11)]
        assert [search(lat) for lat in lats] == [200] * 11
        assert search(lats[0]) == 429  # ten areas are free to repeat, not eleven
        assert search(lats[-1]) == 200
        openmeteo._day.append((time.monotonic(), public_api._SEARCH_CEILING))
        assert search(lats[-1]) == 429  # nor any once the allowance is used

    async def test_simultaneous_free_searches_fetch_an_area_once(
        self, near, monkeypatch
    ):
        """An area can be paid for while forecasts from an earlier search expire."""
        fetch = openmeteo.get

        async def slow_get(*args):
            await asyncio.sleep(0.01)  # let the other requests in
            return await fetch(*args)

        monkeypatch.setattr(openmeteo, "get", slow_get)
        monkeypatch.setattr(public_api, "_nearby_lock", asyncio.Lock())
        params = {"lat": 41.7, "lon": -111.8}
        assert near.get("/api/public/nearby", params=params).status_code == 200
        near.near_calls["weather"] = 0
        openmeteo.reset()  # the forecasts expire
        public_api._nearby_cache.clear()
        transport = httpx.ASGITransport(app=near.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            answers = await asyncio.gather(
                *(c.get("/api/public/nearby", params=params) for _ in range(5))
            )
        assert [r.status_code for r in answers] == [200] * 5
        sites = len(answers[0].json()["sites"])
        assert near.near_calls["weather"] == sites

    def test_overlapping_search_reuses_the_hour_s_weather(self, near):
        near.get("/api/public/nearby", params={"lat": 41.7, "lon": -111.8})
        first = near.near_calls["weather"]
        near.get(
            "/api/public/nearby", params={"lat": 41.9, "lon": -111.8}
        )  # 22 km north
        assert 0 < near.near_calls["weather"] - first < first / 2

    def test_upstream_failure_is_502_without_details(self, near, monkeypatch):
        async def boom(*args):
            raise httpx.ConnectError("secret upstream detail")

        monkeypatch.setattr(openmeteo, "get", boom)
        r = near.get("/api/public/nearby", params={"lat": 41.7, "lon": -111.8})
        assert r.status_code == 502 and "secret" not in r.text


class TestLightPollutionOverlay:
    async def test_drawn_once_for_all_who_ask_together(self, web, monkeypatch):
        loads = []

        def load():
            loads.append(1)
            time.sleep(0.05)  # so that the requests overlap
            return np.full((18, 36), 5.0, dtype=np.float32)

        bins_and_colours = public_api._RASTERS["bortle"][1:]
        monkeypatch.setitem(public_api._RASTERS, "bortle", (load, *bins_and_colours))
        monkeypatch.setattr(public_api, "_raster_lock", asyncio.Lock())
        public_api._raster_png.cache_clear()
        transport = httpx.ASGITransport(app=web.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            answers = await asyncio.gather(
                *(c.get("/api/public/lightpollution.png") for _ in range(4))
            )
        public_api._raster_png.cache_clear()
        assert [r.status_code for r in answers] == [200] * 4 and len(loads) == 1

    def test_png_in_mercator_rows(self, web, monkeypatch):
        import io

        import numpy as np
        from PIL import Image

        from opennight.factors import light_pollution

        raster = np.full((1800, 3600), 1.0, dtype=np.float32)
        raster[480:500, 680:700] = 8.0  # a city near 41N, 111W
        monkeypatch.setattr(light_pollution, "_grid", raster)
        public_api._raster_png.cache_clear()
        r = web.get("/api/public/lightpollution.png")
        public_api._raster_png.cache_clear()
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        img = Image.open(io.BytesIO(r.content))
        assert img.size[0] == 3600 and img.mode == "P" and img.info["transparency"] == 0
        px = np.asarray(img)
        lit = np.argwhere(px == 5)  # top step: Bortle 7+
        assert len(lit) and lit[:, 1].min() >= 680 and lit[:, 1].max() < 700
        # Mercator row of 41N in an image spanning ±75°.
        y_max = np.arcsinh(np.tan(np.radians(75.0)))
        row = (1 - np.arcsinh(np.tan(np.radians(41.0))) / y_max) / 2 * img.size[1]
        assert abs(lit[:, 0].mean() - row) < 15
        assert (px == 0).mean() > 0.99  # dark sky is transparent

    def test_a_row_is_drawn_where_its_cell_is(self, web, monkeypatch):
        # A light-pollution cell begins at a multiple of 0.1 degrees: row 490
        # runs from 41.0 N down to 40.9 N, not from 41.05 to 40.95.
        import io

        from PIL import Image

        from opennight.factors import light_pollution

        raster = np.full((1800, 3600), 1.0, dtype=np.float32)
        raster[490, :] = 8.0
        raster[::2, 0] = 8.0  # and in the first column every second cell
        monkeypatch.setattr(light_pollution, "_grid", raster)
        public_api._raster_png.cache_clear()
        r = web.get("/api/public/lightpollution.png")
        public_api._raster_png.cache_clear()
        px = np.asarray(Image.open(io.BytesIO(r.content)))
        # The page stretches the picture over 75 S to 75 N from edge to edge,
        # so a row of pixels shows the cell that the middle of the row is in.
        y_max = np.arcsinh(np.tan(np.radians(75.0)))
        rows = px.shape[0]
        middle = y_max - (np.arange(rows) + 0.5) * (2 * y_max / rows)
        lat = np.degrees(np.arctan(np.sinh(middle)))
        lit = lat[px[:, 1] == 5]
        assert len(lit) and lit.max() <= 41.0 and lit.min() >= 40.9
        even_cell = np.floor((90.0 - lat) * 10).astype(int) % 2 == 0
        assert ((px[:, 0] == 5) == even_cell).all()

    def test_no_raster_is_404(self, web, monkeypatch):
        from opennight.factors import light_pollution

        monkeypatch.setattr(light_pollution, "_grid", None)
        monkeypatch.setattr(
            light_pollution,
            "_RASTER_PATH",
            light_pollution._RASTER_PATH.with_name("missing.npy"),
        )
        public_api._raster_png.cache_clear()
        assert web.get("/api/public/lightpollution.png").status_code == 404
        public_api._raster_png.cache_clear()


class TestElevationRaster:
    def test_overlay_and_lookup(self, web, monkeypatch):
        import numpy as np

        from opennight.factors import terrain

        raster = np.zeros((1800, 3600), dtype=np.int16)
        raster[480:500, 680:700] = 3000
        monkeypatch.setattr(terrain, "_raster", raster)
        assert (
            terrain.raster_elevation(41.0, -111.0) == 3000.0
            and terrain.raster_elevation(0.0, 0.0) == 0.0
        )
        public_api._raster_png.cache_clear()
        r = web.get("/api/public/elevation.png")
        public_api._raster_png.cache_clear()
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"

    def test_nearby_reads_elevation_from_the_raster(self, near, monkeypatch):
        import numpy as np

        from opennight.factors import terrain

        monkeypatch.setattr(
            terrain, "_raster", np.full((1800, 3600), 2100, dtype=np.int16)
        )
        d = near.get("/api/public/nearby", params={"lat": 41.7, "lon": -111.8}).json()
        assert all(s["elevation"] == 2100 for s in d["sites"])
        assert near.calls["elevation"] == 0

    def test_mercator_resample_of_the_tile_mosaic(self):
        import importlib.util
        from pathlib import Path

        import numpy as np

        spec = importlib.util.spec_from_file_location(
            "download_elevation",
            Path(__file__).parent.parent / "data" / "download_elevation.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mosaic = np.zeros((4096, 4096), dtype=np.float32)
        mosaic[:2048, :2048] = 1000.0  # north-west quarter of the world
        out = mod.mercator_to_grid(mosaic)
        assert out.shape == (1800, 3600)
        assert out[490, 690] == 1000.0  # 41N, 111W
        assert out[490, 2500] == 0.0 and out[1300, 690] == 0.0
        assert out[10, 690] == 0.0  # beyond Web Mercator


class TestHorizonRaster:
    def _load_script(self):
        import importlib.util
        from pathlib import Path

        spec = importlib.util.spec_from_file_location(
            "download_horizon",
            Path(__file__).parent.parent / "data" / "download_horizon.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_a_wall_to_the_north_raises_the_horizon_south_of_it(self):
        import numpy as np

        mod = self._load_script()
        world = 256 * 2**7
        # A mosaic covering 40..43N, 113..110W: flat at 1000 m, a 3000 m plateau north of 41.6N.
        (x0, x1), _ = mod._mercator_xy(0.0, np.array([-113.0, -110.0]), world)
        _, (y0, y1) = mod._mercator_xy(np.array([43.0, 40.0]), 0.0, world)
        x0, y0 = int(x0), int(y0)
        dem = np.full((int(y1) - y0, int(x1) - x0), 1000.0, dtype=np.float32)
        _, wall = mod._mercator_xy(41.6, 0.0, world)
        dem[: int(wall) - y0, :] = 3000.0
        out = mod.horizon_grid(dem, x0, y0, world, 40.5, 42.5, -112.5, -110.5)

        def at(lat, lon):
            return out[round((90 - lat) / 0.1), round((lon + 180) / 0.1)] / 10

        assert at(41.5, -111.5) > 5.0  # 2000 m of wall within 20 km to the north
        assert at(41.0, -111.5) == 0.0  # the wall is beyond the farthest sample
        assert at(42.0, -111.5) == 0.0  # on the plateau: nothing higher to the north
        assert (
            at(45.0, -111.5) == -0.1 and at(41.0, -100.0) == -0.1
        )  # outside the box: no data

    def test_lookup_overlay_and_nearby_scores_use_it(self, near, monkeypatch):
        import numpy as np

        from opennight.factors import terrain

        raster = np.full((1800, 3600), -0.1, dtype=np.float32)
        raster[300:700, 500:900] = 30.0  # a 30 degree horizon across the area
        monkeypatch.setattr(terrain, "_horizon", raster)
        assert (
            terrain.raster_horizon(41.7, -111.8) == 30.0
            and terrain.raster_horizon(10.0, 10.0) is None
        )
        public_api._raster_png.cache_clear()
        r = near.get("/api/public/horizon.png")
        public_api._raster_png.cache_clear()
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"

        blocked = near.get(
            "/api/public/nearby", params={"lat": 50.0, "lon": -111.8}
        ).json()["sites"]
        assert all(s["horizon"] == 30.0 for s in blocked)
        monkeypatch.setattr(terrain, "_horizon", None)
        public_api.reset_caches()
        flat = near.get(
            "/api/public/nearby", params={"lat": 50.0, "lon": -111.8}
        ).json()["sites"]
        assert all(s["horizon"] == 0.0 for s in flat)
        # The oval (55N and up) sits low in the north from 50N: a 30 degree ridge hides it.
        assert (
            max(s["aurora"] for s in flat) > 0
            and max(s["aurora"] for s in blocked) == 0
        )


def _around(node):
    """The four light-pollution cells that touch a 0.1 degree node: a cell begins at one."""
    row, col = node
    return slice(row - 1, row + 1), slice(col - 1, col + 1)


class TestViewpoint:
    """nearby.viewpoint: the best raster cell inside a lattice cell (no I/O)."""

    NODE = None

    @pytest.fixture
    def rasters(self, monkeypatch):
        import numpy as np

        from opennight import lattice
        from opennight.factors import light_pollution, terrain

        nearby.reset_caches()
        bortle = np.full((1800, 3600), 6.0, dtype=np.float32)
        horizon = np.full(
            (1800, 3600), 1.0, dtype=np.float32
        )  # degrees, as load_horizon_raster returns
        elevation = np.full((1800, 3600), 1500, dtype=np.int16)
        monkeypatch.setattr(light_pollution, "_grid", bortle)
        monkeypatch.setattr(terrain, "_horizon", horizon)
        monkeypatch.setattr(terrain, "_raster", elevation)
        node = lattice.lattice_points(41.7, -111.8, 13.0, lattice.LATTICE_KM)[0]

        def cell(dlat, dlon):
            """(row, col) of the raster cell offset from the node's own cell."""
            return (
                int(round((90.0 - round(node.lat, 1)) / 0.1)) - dlat,
                int(round((round(node.lon, 1) + 180.0) / 0.1)) + dlon,
            )

        yield nearby, node, bortle, horizon, elevation, cell
        nearby.reset_caches()

    def test_darkest_cell_wins_when_every_horizon_is_clear(self, rasters):
        nearby, node, bortle, horizon, _, cell = rasters
        bortle[_around(cell(1, -1))] = 2.0
        horizon[cell(1, -1)] = 1.9  # under 2 deg: still "clear"
        lat, lon = nearby.viewpoint(node)
        assert (lat, lon) == (
            round(round(node.lat, 1) + 0.1, 1),
            round(round(node.lon, 1) - 0.1, 1),
        )

    def test_a_blocked_horizon_loses_to_a_brighter_open_one(self, rasters):
        nearby, node, bortle, horizon, _, cell = rasters
        bortle[_around(cell(1, 0))] = 2.0
        horizon[cell(1, 0)] = 8.0  # dark but behind a ridge
        assert nearby.viewpoint(node) != (
            round(round(node.lat, 1) + 0.1, 1),
            round(node.lon, 1),
        )

    def test_no_horizon_data_loses_to_a_known_horizon(self, rasters):
        nearby, node, bortle, horizon, _, cell = rasters
        bortle[_around(cell(1, 0))] = 1.0
        horizon[cell(1, 0)] = -0.1  # outside the raster's box: no data
        assert nearby.viewpoint(node) != (
            round(round(node.lat, 1) + 0.1, 1),
            round(node.lon, 1),
        )

    def test_stays_inside_the_lattice_cell(self, rasters):
        nearby, node, bortle, *_, cell = rasters
        bortle[_around(cell(3, 0))] = 1.0  # 0.3 deg north: outside a 25 km cell
        lat, _ = nearby.viewpoint(node)
        assert abs(lat - node.lat) <= 0.113

    def test_open_water_is_skipped(self, rasters):
        nearby, node, bortle, _, elevation, cell = rasters
        bortle[_around(cell(0, 1))] = 1.0
        elevation[cell(0, 1)] = 0
        assert nearby.viewpoint(node) != (
            round(node.lat, 1),
            round(round(node.lon, 1) + 0.1, 1),
        )

    def test_node_itself_without_rasters(self, near, monkeypatch):
        from opennight.factors import light_pollution

        monkeypatch.setattr(light_pollution, "_grid", None)
        monkeypatch.setattr(
            light_pollution,
            "_RASTER_PATH",
            light_pollution._RASTER_PATH.with_name("missing.npy"),
        )
        d = near.get("/api/public/nearby", params={"lat": 41.7, "lon": -111.8}).json()
        assert all(
            (s["spot_lat"], s["spot_lon"]) == (s["lat"], s["lon"]) for s in d["sites"]
        )

    def test_nearby_scores_and_fetches_cloud_at_the_viewpoint(self, near, rasters):
        nearby, node, bortle, _, _, cell = rasters
        bortle[_around(cell(1, 0))] = 2.0
        d = near.get("/api/public/nearby", params={"lat": 41.7, "lon": -111.8}).json()
        site = min(
            d["sites"],
            key=lambda s: abs(s["lat"] - node.lat) + abs(s["lon"] - node.lon),
        )
        assert (site["spot_lat"], site["spot_lon"]) == (
            round(round(node.lat, 1) + 0.1, 1),
            round(node.lon, 1),
        )
        assert site["bortle"] == 2.0 and (site["lat"], site["lon"]) == (
            node.lat,
            node.lon,
        )


def _run_node(script: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    out = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, check=True
    )
    return json.loads(out.stdout)


def test_forecast_hours_keep_local_minutes():
    for page, script in (("index", "dashboard"), ("meteors", "meteors")):
        html = (common.STATIC_DIR / f"{page}.html").read_text()
        assert html.index("/static/forecast_time.js") < html.index(
            f"/static/{script}.js"
        )

    seen = _run_node(
        "process.env.TZ = 'UTC';"
        + (common.STATIC_DIR / "forecast_time.js").read_text()
        + """
        const iso = "2026-01-10T02:00:00Z";
        const matches = (zone, options) =>
          hourText(iso, zone) === new Date(iso).toLocaleString([], { timeZone: zone, ...options });
        const full = { hour: "numeric", minute: "2-digit" };
        console.log(JSON.stringify({
          half: matches("America/St_Johns", full),
          quarter: matches("Asia/Kathmandu", full),
          whole: matches("UTC", { hour: "numeric" }),
          fallback: hourText(iso, "No/Zone") === hourText(iso, "UTC"),
        }));
        """
    )
    assert seen == {"half": True, "quarter": True, "whole": True, "fallback": True}


def test_a_shared_photo_is_dated_where_it_was_taken():
    seen = _run_node(
        "process.env.TZ = 'America/Phoenix';"
        + (common.STATIC_DIR / "photo_view.js").read_text()
        + "const p = { observed_at: '2026-10-31T06:31:00Z', lat: 46.8, lon: -92.1,"
        " saw_aurora: true, intensity: 2, kp: null };"
        "const day = z => photoTime(Object.assign({ timezone: z }, p), { day: 'numeric' });"
        "console.log(JSON.stringify([day('America/Chicago'), day(null),"
        " photoCaption(Object.assign({ timezone: 'No/Zone' }, p)).includes('UTC')]));"
    )
    # Half past one at night there is still the day before in Arizona.
    assert seen == ["31", "30", True]


# As much of a page as nav.js touches: the links, and what is put before them.
_HEADER = """
const on = {}, attrs = {}, button = { setAttribute(k, v) { attrs[k] = v; },
  getAttribute: k => attrs[k], closest: () => null, focus() { button.focused = true; } };
const nav = { querySelector: () => ({ textContent: "Sky chart" }),
  parentNode: { insertBefore(b, n) { if (b === button && n === nav) button.placed = true; } } };
globalThis.document = { querySelector: () => nav, createElement: () => button,
  addEventListener: (e, f) => { on[e] = f; } };
"""


def test_the_menu_opens_and_closes():
    seen = _run_node(
        "globalThis.localStorage = { getItem: () => null };"
        "globalThis.fetch = () => Promise.resolve({ ok: false });"
        + _HEADER
        + (common.STATIC_DIR / "nav.js").read_text()
        + "const seen = [], now = () => seen.push(attrs['aria-expanded']);"
        "now(); on.click({ target: button }); now(); on.click({ target: button }); now();"
        "on.click({ target: button });"
        "let stopped = 0; const tap = { target: { closest: s => s === '#map' },"
        " stopPropagation() { stopped++; } };"
        "on.click(tap); now(); on.click(tap);"  # the second tap is for the map
        "on.click({ target: button }); on.keydown({ key: 'Escape' }); now();"
        "console.log(JSON.stringify({ seen, text: button.textContent,"
        " stopped, placed: button.placed, focused: button.focused }));"
    )
    assert seen == {
        "seen": ["false", "true", "false", "false", "false"],
        "text": "Sky chart",
        "stopped": 1,
        "placed": True,
        "focused": True,
    }


def test_opening_a_page_clears_the_sites_notifications():
    seen = _run_node(
        "globalThis.localStorage = { getItem: () => null };"
        "globalThis.fetch = () => Promise.resolve({ ok: false });"
        + _HEADER
        + """
const closed = [];
let waiting = ["alert", "thanks"];
const worker = { getRegistration: async () => ({ getNotifications: async () =>
  waiting.splice(0).map(n => ({ close() { closed.push(n); } })) }) };
const browser = serviceWorker => Object.defineProperty(globalThis, "navigator",
  { configurable: true, value: serviceWorker ? { serviceWorker } : {} });
const settle = () => new Promise(r => setImmediate(r));
document.visibilityState = "visible";
browser(worker);
"""
        + (common.STATIC_DIR / "nav.js").read_text()
        + """
(async () => {
  await settle();
  const atLoad = closed.splice(0);
  // The installed app comes back without loading a page again.
  waiting = ["test"];
  document.visibilityState = "hidden";
  on.visibilitychange();
  await settle();
  const hidden = closed.splice(0);
  document.visibilityState = "visible";
  on.visibilitychange();
  await settle();
  const back = closed.splice(0);
  // A browser without workers, one that has none for this site, and one
  // that refuses: the page is the same with the notifications left.
  browser(null);
  on.visibilitychange();
  browser({ getRegistration: async () => undefined });
  on.visibilitychange();
  browser({ getRegistration: async () => { throw new Error("refused"); } });
  on.visibilitychange();
  await settle();
  console.log(JSON.stringify({ atLoad, hidden, back, after: closed }));
})();
"""
    )
    assert seen == {
        "atLoad": ["alert", "thanks"],
        "hidden": [],
        "back": ["test"],
        "after": [],
    }


def test_a_click_outside_a_pop_up_closes_it():
    for name in ("dashboard.js", "gallery.js", "observations.js", "photo_view.js"):
        assert "function closeOutside" not in (common.STATIC_DIR / name).read_text()
    seen = _run_node(
        "globalThis.localStorage = { getItem: () => null };"
        "globalThis.fetch = () => Promise.resolve({ ok: false });"
        + _HEADER
        + (common.STATIC_DIR / "nav.js").read_text()
        + "let closed = 0; const box = { close() { closed++; },"
        " getBoundingClientRect: () => ({ left: 10, right: 90, top: 10, bottom: 90 }) };"
        "const click = (target, x, y) => { closeOutside.call(box, { target, clientX: x, clientY: y });"
        " return closed; };"
        # On the pop-up's padding, on something inside it, then on the dimmed page.
        "console.log(JSON.stringify([click(box, 50, 50), click({}, 5, 5), click(box, 5, 50)]));"
    )
    assert seen == [0, 0, 1]


def test_the_kept_place_is_forgotten_and_a_device_location_loses_its_name():
    nav = (common.STATIC_DIR / "nav.js").read_text()
    kept = _run_node(
        "const s = {};"
        "globalThis.localStorage = { getItem: () => null };"
        "globalThis.sessionStorage = { getItem: k => s[k] ?? null,"
        " setItem: (k, v) => { s[k] = v; }, removeItem: k => { delete s[k]; } };"
        "globalThis.fetch = () => Promise.resolve({ ok: false });"
        + _HEADER
        + nav
        + "lastPlace.set(41.9, 12.5, 'Rome');"
        "const out = { name: lastPlace.label(41.9, 12.5), other: lastPlace.label(1, 2) ?? null };"
        "lastPlace.set(40.8, -111.9, 'Your location');"
        "out.here = lastPlace.get(); lastPlace.forget(); out.gone = lastPlace.get();"
        "console.log(JSON.stringify(out));"
    )
    assert kept == {
        "name": "Rome",
        "other": None,
        "here": {"lat": 40.8, "lon": -111.9},
        "gone": None,
    }


def test_cloud_falls_back_to_the_cells_when_an_hour_does_not_load():
    """Run the page's own drawCloud and slider handler against a stand-in for Leaflet."""
    js = (common.STATIC_DIR / "dashboard.js").read_text()
    draw = js[js.index("  function drawCloud()") : js.index("  function drawRaster()")]
    slide = js[js.index("  var cloudTimer = null;") : js.index("  // ── Conditions ─")]
    seen = _run_node(
        "var on = {}, map = {}, input, drawn = 0, cloudLoaded, lpOverlay, CLOUD_WMS = '';"
        "var state = { layer: 'cloud', noRaster: {} };"
        "function drawAll() { drawn++; } function showCloudHour() {}"
        "var said; function banner(t) { said = t; }"
        "function wmsTime() { return ''; }"
        "function setTimeout(f) { f(); } function clearTimeout() {}"
        "function $() { return { addEventListener: (_, f) => { input = f; } }; }"
        "var L = { tileLayer: { wms: () => ({ on: (e, f) => { on[e] = f; },"
        " addTo() {}, setParams() {} }) } };"
        + draw
        + slide
        + "drawCloud(); on.tileload(); on.tileerror();"  # one lost tile is no outage
        "var out = [drawn]; input(); on.tileerror(); out.push(drawn);"
        "console.log(JSON.stringify({ drawn: out, off: state.noRaster.cloud, said }));"
    )
    assert seen.pop("said").startswith("The cloud map did not answer.")
    assert seen == {"drawn": [0, 1], "off": True}


def test_a_reload_draws_the_layer_that_the_browser_kept_in_the_list():
    """Firefox restores the list and the switch, and the page drew the oval over the score."""
    js = (common.STATIC_DIR / "dashboard.js").read_text()
    start = js[js.index("  // ── Start ─") :].splitlines()[1]
    pick = js[js.index("  function pickLayer()") : js.index('  $("layer").addEvent')]
    oval = js[js.index("  function drawOval()") : js.index("  // Loaded before it is")]
    seen = _run_node(
        "var els = { layer: { value: 'overhead' }, 'in-view': { checked: true },"
        " 'in-view-row': { hidden: true } }; function $(id) { return els[id]; }"
        "var state = { layer: 'score', noRaster: {}, oval: { src: 'oval.png?1' } };"
        "var drawn = [], ovalLayer = { clearLayers() { drawn = []; } };"
        "var L = { imageOverlay: (src, box, o) => ({ addTo() { drawn.push([src, o.zIndex]); } }) };"
        "function drawAll() { drawOval(); }"
        + oval
        + pick
        + start
        + "\nvar out = { layer: state.layer, off: els['in-view-row'].hidden, drawn };"
        "els.layer.value = 'score'; pickLayer(); out.score = [state.layer, drawn.length];"
        "console.log(JSON.stringify(out));"
    )
    assert seen["layer"] == "aurora"
    assert not seen["off"]
    assert seen["score"] == ["score", 0]
    # Three worlds, each above the canvas (100) that "best spots" is drawn on.
    assert [src for src, _ in seen["drawn"]] == ["oval.png?1"] * 3
    assert all(z > 100 for _, z in seen["drawn"])


# As much of an element as the pages' scripts use here: its text and what was put in it.
_ELEMENTS = """
function node() {
  return { kids: [], hidden: false, text: "", appendChild(k) { this.kids.push(k); },
    scrollIntoView() {},
    set textContent(t) { this.text = t; this.kids = []; }, get textContent() { return this.text; } };
}
var els = {};
function $(id) { return els[id] || (els[id] = node()); }
function el(tag, cls, text) { var n = node(); n.textContent = text; return n; }
"""


def test_best_spots_say_when_they_were_scored_and_leave_a_map_that_moved_on():
    """Left open, the tab drew the scores of 8 PM into a map updated at 11 PM."""
    js = (common.STATIC_DIR / "dashboard.js").read_text()
    # Dropped where a new map arrives, before it is drawn around the old cells.
    assert js.count("        dropOldNear();\n        drawAll(); showUpdated();") == 1
    near = js[
        js.index("  function showNear(origin)") : js.index("  function clearPoint()")
    ]
    seen = _run_node(
        _ELEMENTS + "function clock(iso, zone) { return '<' + iso + ' ' + zone + '>'; }"
        "function coord(lat, lon) { return lat + ', ' + lon; }"
        "var drawn = 0; function drawGrid() { drawn++; } function drawNear() {}"
        "function getJSON() { return new Promise(function () {}); }"
        "function at(min) { return new Date(Date.now() - min * 60000).toISOString(); }"
        "function said() { return $('near').kids.map(function (k) { return k.text; }); }"
        "var scored = at(29), old = { computed_at: scored, timezone: 'America/Denver',"
        " lat: 41.7, lon: -111.8, sites: [] };"
        "var state = { point: {}, near: old };"
        + near
        + "showNear('Logan'); var out = { title: $('near-title').text === "
        "'Best within 3 h of Logan, scored at <' + scored + ' America/Denver>' };"
        "dropOldNear(); out.kept = state.near !== null;"
        "old.computed_at = at(31); dropOldNear();"
        "out.near = state.near; out.hidden = $('near-sec').hidden; out.said = said();"
        # Searched again before the old answer was dropped, and a new map comes meanwhile.
        "state.near = old; loadNear(41.7, -111.8, 'Logan'); out.forgotten = state.near;"
        "out.drawn = drawn; dropOldNear(); out.searching = said();"
        "console.log(JSON.stringify(out));"
    )
    (said,) = seen.pop("said")
    assert said.startswith("Too old to show") and "score the area again" in said
    assert seen.pop("searching") == ["Scoring the area around 41.7, -111.8…"]
    assert seen == {
        "title": True,
        "kept": True,
        "near": None,
        "hidden": False,
        "forgotten": None,
        "drawn": 1,  # without the cells of the answer before
    }


def test_the_map_page_tells_the_time_at_the_place_and_draws_centred_rasters_there():
    js = (common.STATIC_DIR / "dashboard.js").read_text()
    clock = next(line for line in js.splitlines() if "function clock(" in line)
    seen = _run_node(
        (common.STATIC_DIR / "forecast_time.js").read_text()
        + clock
        + "console.log(JSON.stringify(['America/Chicago', 'Asia/Kolkata'].map(function (z) {"
        " return clock('2026-01-15T07:04:00Z', z).slice(0, 5); })));"  # with or without AM
    )
    assert seen == ["01:04", "12:34"]
    # An elevation or horizon cell is centred on a multiple of 0.1°, so its
    # picture begins half a cell west of the light pollution's.
    assert 'name === "bortle" ? LP_BOUNDS : [[-75, -180.05], [75, 179.95]]' in js


def test_the_rest_of_noaas_day_is_a_forecast_on_the_kp_chart_and_in_the_storm_line():
    """
    NOAA calls the current UTC day "estimated", its hours to come too.

    In the evening in the US that is the night to come: it was drawn as measured,
    and left out of the storm's strongest hours.
    """
    js = (common.STATIC_DIR / "dashboard.js").read_text()
    chart = js[js.index("  function drawKp(") : js.index('  $("kp-about-open")')]
    storm = js[js.index("  var STORMS") : js.index("  function getJSON(")]
    seen = _run_node(
        "function node(tag, a) { return { tag, a, style: {}, kids: [], clientWidth: 400, text: '',"
        " appendChild(k) { this.kids.push(k); }, addEventListener() {},"
        " set textContent(t) { this.text = t; this.kids = []; },"
        " get textContent() { return this.text + this.kids.map(k => k.textContent).join(''); } }; }"
        "var els = {}, $ = id => els[id] || (els[id] = node()), svg = node,"
        " el = (tag, cls, text) => { var n = node(tag, {}); n.text = text || ''; return n; },"
        " document = { createTextNode: t => ({ textContent: t }) };"
        "Date.now = () => Date.parse('2027-01-02T01:00Z');"
        + chart
        + storm
        + "var steps = [['2027-01-01T21:00Z', 7, 'observed'], ['2027-01-02T00:00Z', 4, 'estimated'],"
        " ['2027-01-02T03:00Z', 6, 'estimated'], ['2027-01-03T00:00Z', 5, 'predicted']]"
        " .map(([time, kp, kind]) => ({ time, kp, kind }));"
        "drawKp({ now: '2027-01-02T01:00Z', steps });"
        "showStorm({ level: 2, start: '2027-01-01T00:00Z', end: '2027-01-04T00:00Z' }, steps);"
        "console.log(JSON.stringify([$('kp-chart').kids[0].kids.filter(k => k.tag === 'rect'"
        " && /^bar/.test(k.a.class)).map(k => k.a.class), $('storm').textContent,"
        # A copy of the file from before 00 UTC: the block that has begun is still a forecast.
        " (drawKp({ now: '2027-01-03T00:10Z', steps }), $('kp-chart').kids[0].kids"
        ".filter(k => k.tag === 'rect' && /^bar/.test(k.a.class)).pop().a.class)]));"
    )
    assert seen[0] == ["bar", "bar", "bar predicted", "bar predicted"]
    assert seen[1].endswith(": Kp 6.")
    assert seen[2] == "bar predicted"


def test_the_kp_pop_up_marks_the_row_that_kp_now_is_in():
    page = (common.STATIC_DIR / "index.html").read_text()
    scale = page[page.index('id="kp-scale"') : page.index("</dl>")]
    rows = re.findall("<dt>(.+?)</dt>", scale)
    js = (common.STATIC_DIR / "dashboard.js").read_text()
    show = js[
        js.index("  function showConditions(") : js.index("  function showUpdated(")
    ]
    seen = _run_node(
        f"var rows = {json.dumps(rows)}.map(t => ({{ textContent: t, on: false,"
        " classList: { toggle(c, on) { this.row.on = on; } },"
        " setAttribute() {}, removeAttribute() {} }));"
        "rows.forEach(r => { r.classList.row = r; });"
        "var $ = () => ({ querySelectorAll: () => rows });" + show + "function at(kp) {"
        " showConditions({ kp: { value: kp, level: '' }, ovation: { north_edge_lat: null },"
        "  calibration: {} });"
        " return rows.filter(r => r.on).map(r => r.textContent); }"
        "console.log(JSON.stringify([0, 2.67, 3, 4.67, 5, 8.67, 9].map(at)));"
    )
    assert seen == [["0–2"], ["0–2"], ["3–4"], ["3–4"], ["5"], ["8"], ["9"]]


def test_the_solar_wind_scale_grows_to_fit_and_a_bad_value_cannot_hang_it():
    js = (common.STATIC_DIR / "dashboard.js").read_text()
    chart = js[js.index("  function windChart(") : js.index('  $("wind-open")')]
    signed = js[js.index("  function signed(") : js.index("  function clearWind(")]
    seen = _run_node(
        "function node(tag, a) { return { tag, a, style: {}, kids: [], clientWidth: 400,"
        " appendChild(k) { this.kids.push(k); }, setAttribute() {}, addEventListener() {} }; }"
        "var svg = node, el = (tag) => node(tag, {}), state = {};"
        + signed
        + chart
        + "function draw(key, lo, hi, values) {"
        " state.wind = values.map((v, i) => ({ time: new Date(3e5 * i).toISOString(), [key]: v }));"
        " var box = node(), known = state.wind.filter(s => s[key] !== null);"
        " windChart(box, { key, name: '', unit: '', lo, hi, digits: 0 }, known, false);"
        " var kids = box.kids[0].kids;"
        " return [kids.filter(k => k.tag === 'text').map(k => k.textContent),"
        "  kids.find(k => k.a.class === 'line ' + key).a.d.match(/[Mh]/g).join('')]; }"
        "console.log(JSON.stringify([draw('bz', -10, 10, [-25, 3]),"
        " draw('speed', 0, 800, [900, null, null, 500]), draw('speed', 0, 800, [-9999])]));"
    )
    assert seen == [
        [["−40", "0", "+40"], "Mh"],
        [["0", "800", "1600"], "MhMh"],  # a gap in the data is a gap in the line
        [["0", "400", "800"], "Mh"],
    ]


def test_the_aurora_power_chart_has_a_line_for_each_hemisphere():
    js = (common.STATIC_DIR / "dashboard.js").read_text()
    chart = js[js.index("  function windChart(") : js.index('  $("wind-open")')]
    signed = js[js.index("  function signed(") : js.index("  function clearWind(")]
    seen = _run_node(
        "function node(tag, a) { return { tag, a, style: {}, kids: [], clientWidth: 400,"
        " appendChild(k) { this.kids.push(k); }, setAttribute() {}, addEventListener() {} }; }"
        "var svg = node, el = (tag) => node(tag, {}), state = {};"
        + signed
        + chart
        + "function draw(rows) {"
        " state.wind = rows.map(([power, south], i) =>"
        "  ({ time: new Date(3e5 * i).toISOString(), power, power_south: south }));"
        " var box = node();"
        " windChart(box, { key: 'power', also: 'power_south', name: '', unit: 'GW', lo: 0, hi: 60,"
        "  digits: 0 }, state.wind, false);"
        " var kids = box.kids[0].kids;"
        " return [kids.filter(k => k.tag === 'text')[2].textContent,"
        "  ...['power', 'power_south'].map(c => (kids.find(k => k.a.class === 'line ' + c)"
        "   .a.d.match(/[ML]/g) || []).join(''))]; }"
        "console.log(JSON.stringify([draw([[36, 30], [37, 31]]), draw([[36, 70], [37, null]])]));"
    )
    # The scale fits the larger of the two; a missing value leaves only its own line short.
    assert seen == [["60", "ML", "ML"], ["120", "ML", "M"]]


def test_the_meteor_page_asks_again_when_seen_an_hour_later():
    """It never loaded again: the next day it still told of last night."""
    js = (common.STATIC_DIR / "meteors.js").read_text()
    place = js[js.index("  var asked = 0;") : js.index("  // The same search as")]
    seen = _run_node(
        _ELEMENTS + "var calls = [], waiting = [], on = {}, kept = 0, now = 1e12, zone;"
        "Date.now = () => now;"
        "var document = { hidden: false, addEventListener: (e, f) => { on[e] = f; } };"
        "var history = { replaceState() { kept++; } }, lastPlace = { set() { kept++; } };"
        "function getJSON(url) { calls.push(url);"
        " return new Promise((ok, no) => waiting.push({ ok, no })); }"
        "function showTonight() { $('tonight').hidden = false; }"
        "var tick = () => new Promise(done => setTimeout(done));"
        "$('tonight').hidden = $('showers-sec').hidden = true;"
        + place
        + "(async function () {"
        "show(40.76, -111.89, 'Salt Lake City');"
        "waiting.shift().ok({ timezone: null, showers: [] }); await tick();"
        "now += 59 * 60000; on.visibilitychange();"  # too soon
        "now += 2 * 60000; document.hidden = true; on.visibilitychange();"
        "var out = { hidden: calls.length }, chosen = choice;"
        "document.hidden = false; on.visibilitychange();"
        # Nobody chose a place: a lookup that waits still counts, and nothing is said.
        "out.quiet = choice === chosen; out.said = [$('message').text];"
        "on.visibilitychange(); out.once = calls.length;"  # asked a moment ago
        # No signal at a dark site: what is shown stays, and the next look asks again.
        "waiting.shift().no(new Error('offline')); await tick();"
        "out.said.push($('message').text);"
        "out.shown = !$('tonight').hidden && !$('showers-sec').hidden;"
        "on.visibilitychange(); out.calls = calls; out.kept = kept;"
        "console.log(JSON.stringify(out)); })();"
    )
    assert seen == {
        "hidden": 1,
        "quiet": True,
        "said": ["Showing Salt Lake City."] * 2,
        "once": 2,
        "shown": True,
        "calls": ["/api/public/meteors?lat=40.8&lon=-111.9"] * 3,
        "kept": 2,  # the address bar and the kept place are written once
    }


def test_the_meteor_page_dates_its_night():
    """A night has the date of its evening, in the place's zone, after midnight too."""
    js = (common.STATIC_DIR / "meteors.js").read_text()
    words = js[js.index("  var zone = null;") : js.index("  // A rate is an estimate")]
    tonight = js[
        js.index("  function showTonight(d)") : js.index("  // ── Each shower")
    ]
    seen = _run_node(
        _ELEMENTS
        + "function drawNight() {}"
        + (common.STATIC_DIR / "forecast_time.js").read_text()  # the page's `when`
        + words
        + tonight
        + "zone = 'America/Denver';"  # seven hours behind UTC in winter
        "function title(first, now) { showTonight({ showers: [], cloud_forecast: true,"
        " bortle: 4, hours: first ? [{ time: first, sun_alt: -30, rate: 0 }] : [],"
        " computed_at: now }); return $('tonight-title').text; }"
        # Noon there on a day is that day in any language of the machine.
        "function noon(date) { return 'Tonight, ' + day(date + 'T19:00:00Z'); }"
        "console.log(JSON.stringify({"
        " evening: title('2026-12-31T04:00:00Z') === noon('2026-12-30'),"  # 9 PM
        " late: title('2026-12-31T08:00:00Z') === noon('2026-12-30'),"  # 1 AM
        " next: title('2027-01-01T01:00:00Z') === noon('2026-12-31'),"  # 6 PM
        " midnight_sun: title(null, '2026-12-31T04:00:00Z') === noon('2026-12-30'),"
        " differ: noon('2026-12-30') !== noon('2026-12-31') }));"
    )
    assert seen == {
        "evening": True,
        "late": True,
        "next": True,
        "midnight_sun": True,  # today's date where the sun does not set
        "differ": True,
    }


def test_the_meteor_page_lists_showers_on_one_scale():
    """Each had a bar as wide as its own ZHR: 10 an hour looked as good as 150."""
    js = (common.STATIC_DIR / "meteors.js").read_text()
    words = js[js.index("  var zone = null;") : js.index("  // ── Tonight")]
    rows = js[js.index("  // ── Each shower") : js.index("  // ── A place")]
    seen = _run_node(
        _ELEMENTS
        + "var bare = node; node = function () { var n = bare(); n.style = {}; return n; };"
        + (common.STATIC_DIR / "forecast_time.js").read_text()
        + words
        + rows
        + "function shower(name, zhr, rate, reason) { return { name: name, zhr: zhr,"
        " active: false, peak: '2027-08-13T08:00:00Z', start: '2027-07-17', end: '2027-08-24',"
        " peak_reason: reason || null, peak_night: reason ? null : { time: '2027-08-13T10:00:00Z',"
        " rate: rate, radiant_alt: 50, radiant_az: 40, limit: 'moon', factors: { moon: 0.5,"
        " activity: 1, radiant: 1, lp: 1, twilight: 1, cloud: 1 }, cloud: null } }; }"
        "function text(n) { return (n.text || '') + n.kids.map(text).join(''); }"
        # date, name, bars, count
        "function told(s) { var line = showerRow(s, 150, null).kids[0].kids;"
        " return [line[2].kids.map(function (i) { return i.style.width; }), text(line[3])]; }"
        "console.log(JSON.stringify([told(shower('Geminids', 150, 27)),"
        " told(shower('Ursids', 15, 0.4)), told(shower('Lyrids', 30, 0, 'radiant')),"
        " told(shower('Perseids', 75, 0, 'past'))]));"
    )
    unit = " meteors an hour under a perfect sky"  # for a screen reader
    assert seen == [
        [["100%", "18%"], "about 25 of 150" + unit],
        [["10%", f"{0.4 / 150 * 100}%"], "under 1 of 15" + unit],
        [["20%", "0%"], "0 of 30" + unit],
        [["50%", "0%"], "over"],
    ]


def test_the_installed_app_is_dark(api):
    """Without a manifest Android puts the see-through logo on a white tile."""
    manifest = api.get("/static/manifest.webmanifest").json()
    assert manifest["background_color"] == manifest["theme_color"] == "#15181d"
    assert "--surface: #15181d;" in api.get("/static/style.css").text
    for icon in manifest["icons"]:
        picture = Image.open(io.BytesIO(api.get(icon["src"]).content))
        assert "x".join(map(str, picture.size)) == icon["sizes"]
        assert picture.mode == "RGB"  # nothing to see through
    for page in common.STATIC_DIR.glob("*.html"):
        assert 'rel="manifest"' in page.read_text(), page.name


class TestSolarWindEndpoints:
    def test_wind_and_watch(self, web, monkeypatch):
        now = dt.datetime(2026, 12, 31, 6, tzinfo=dt.UTC)

        async def wind(client):
            return [solar_wind.WindStep(now, -4.2, 512.0, None, 19.0, 17.0)]

        async def watch(client):
            return None

        monkeypatch.setattr(public_api, "fetch_solar_wind", wind)
        monkeypatch.setattr(public_api, "fetch_storm_watch", watch)
        assert web.get("/api/public/solar-wind").json() == {
            "steps": [
                {
                    "time": "2026-12-31T06:00:00Z",
                    "bz": -4.2,
                    "speed": 512.0,
                    "density": None,
                    "power": 19.0,
                    "power_south": 17.0,
                }
            ]
        }
        assert web.get("/api/public/storm-watch").json() == {"watch": None}

        async def storm(client):
            return solar_wind.StormWatch(2, now, now + dt.timedelta(days=1))

        monkeypatch.setattr(public_api, "fetch_storm_watch", storm)
        assert web.get("/api/public/storm-watch").json()["watch"] == {
            "level": 2,
            "start": "2026-12-31T06:00:00Z",
            "end": "2027-01-01T06:00:00Z",
        }

    def test_503_when_noaa_is_down(self, web, monkeypatch):
        monkeypatch.setattr(solar_wind, "_cache", None)
        monkeypatch.setattr(solar_wind, "_watch_cache", None)
        assert web.get("/api/public/solar-wind").status_code == 503
        assert web.get("/api/public/storm-watch").status_code == 503
