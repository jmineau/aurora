"""
Reach ("worth the drive") alerts.

The grid, drive time and threshold rule, batched Open-Meteo fetches, site choice,
the alert text, the check-cycle wiring and reply labelling.

Offline: Open-Meteo and OSRM are an ``httpx.MockTransport``, OVATION is a
synthetic grid placed in the module cache, and the reverse geocoder is stubbed.
"""

import datetime as dt
from types import SimpleNamespace as NS

import httpx
import pytest

from opennight import channels, geocoding, lattice, messages, openmeteo, reach, roads
from opennight.checker import AuroraChecker
from opennight.config import settings
from opennight.db import AlertLog, Observation, ReachSite, Subscription
from opennight.factors import ovation as ovation_module
from opennight.factors.aod import AODResult
from opennight.factors.kp import KpResult
from opennight.factors.light_pollution import LightPollutionResult
from opennight.factors.terrain import TerrainResult
from opennight.factors.weather import WeatherResult
from opennight.observations import record_observation

HOME = (41.7, -111.8)  # N Utah
NIGHT = dt.datetime(2026, 1, 15, 8, 0, tzinfo=dt.UTC)  # 01:00 MST
NOON = dt.datetime(2026, 1, 15, 19, 0, tzinfo=dt.UTC)  # 12:00 MST
CLEAR_NORTH_OF = 42.4  # the fake cloud deck ends here
PHONE = "+15551234567"
ROAD_OFFSET = 0.02  # degrees from a site to the fake road beside it


# ── Pure: distance, drive time, threshold rule, grid ──────────────────────────


class TestDriveRule:
    def test_haversine(self):
        assert lattice.haversine_km(41.0, -111.8, 42.0, -111.8) == pytest.approx(
            111.2, abs=0.2
        )
        assert lattice.haversine_km(*HOME, *HOME) == 0.0

    def test_drive_time_is_straight_line_times_1_4(self):
        # 80 km straight line -> 112 km of road -> 84 min at 80 km/h.
        assert lattice.drive_minutes(80.0) == pytest.approx(84.0)
        assert lattice.radius_km(lattice.drive_minutes(123.0)) == pytest.approx(123.0)

    def test_threshold_rises_per_hour_of_driving(self, monkeypatch):
        assert reach.drive_penalty(0.0) == 0.0
        assert reach.drive_penalty(60.0) == 10.0
        assert reach.drive_penalty(150.0) == 25.0
        monkeypatch.setattr(reach.settings, "reach_penalty_per_hour", 4.0)
        assert reach.drive_penalty(90.0) == 6.0

    @pytest.mark.parametrize(
        "bearing,name", [(0, "N"), (20, "NNE"), (90, "E"), (225, "SW"), (350, "N")]
    )
    def test_compass(self, bearing, name):
        assert lattice.compass(bearing) == name


class TestGrid:
    def test_points_are_inside_the_radius_and_about_25_km_apart(self):
        pts = lattice.lattice_points(*HOME, 150.0, 25.0)
        assert all(lattice.haversine_km(*HOME, p.lat, p.lon) <= 150.0 for p in pts)
        # About one node per 25 km x 25 km of the disc.
        assert len(pts) == pytest.approx(3.14159 * 150**2 / 25**2, rel=0.1)
        by_key = {p.key: p for p in pts}
        here = min(pts, key=lambda p: lattice.haversine_km(*HOME, p.lat, p.lon))
        _, row, col = here.key.split(":")
        east = by_key[f"25:{row}:{int(col) + 1}"]
        assert lattice.haversine_km(
            here.lat, here.lon, east.lat, east.lon
        ) == pytest.approx(25.0, abs=0.2)
        # Rows are 25 km apart in latitude (their columns do not line up).
        lats = sorted({p.lat for p in pts})
        assert lats[1] - lats[0] == pytest.approx(25.0 / 111.195, abs=1e-4)

    def test_lattice_is_global_so_neighbours_share_sites(self):
        a = {p.key for p in lattice.lattice_points(*HOME, 100.0, 25.0)}
        b = {
            p.key
            for p in lattice.lattice_points(HOME[0] + 0.3, HOME[1] + 0.2, 100.0, 25.0)
        }
        assert len(a & b) > len(a) / 2
        assert len({p.key for p in lattice.lattice_points(*HOME, 100.0, 25.0)}) == len(
            a
        )

    def test_keys_differ_by_spacing_and_empty_radius(self):
        assert not {p.key for p in lattice.lattice_points(*HOME, 60.0, 25.0)} & {
            p.key for p in lattice.lattice_points(*HOME, 60.0, 30.0)
        }
        assert lattice.lattice_points(*HOME, 0.0, 25.0) == []

    def test_southern_hemisphere_and_high_latitude(self):
        assert lattice.lattice_points(-45.0, 170.0, 60.0, 25.0)
        assert lattice.lattice_points(
            69.6, 18.9, 60.0, 25.0
        )  # Tromso: wider longitude steps


# ── Alert text ────────────────────────────────────────────────────────────────

SITE_D = {
    "visibility_score": 62.0,
    "calibrated": True,
    "kp_index": 6.3,
    "forecast_time": "2026-11-06T08:40:00+00:00",
    "checked_at": "2026-11-06T08:10:00+00:00",
}
HOME_D = {"visibility_score": 15.2, "calibrated": True}


def _one_line(text: str) -> None:
    assert len(text) <= messages.MAX_CHARS
    assert text.isascii() and "\n" not in text
    assert not {c for c in text if c not in messages.GSM7_BASIC}
    assert text.endswith(messages.REPLY_PROMPT)


class TestReachAlertText:
    def test_example_line(self):
        text = messages.format_reach_alert(
            "Logan UT", SITE_D, "SLC", HOME_D, 80.0, "America/Denver", (41.924, -111.81)
        )
        assert text == (
            "OpenNight aurora: Logan UT 41.924,-111.810 (1h20) 62%. SLC 15%. Kp 6.3, 01:10-01:40 MST. "
            "Saw it? Reply Y or N"
        )
        _one_line(text)

    def test_uncalibrated_scores_are_not_called_percent(self):
        text = messages.format_reach_alert(
            "85km NNE",
            {**SITE_D, "calibrated": False},
            "N Utah",
            {**HOME_D, "calibrated": False},
            45.0,
            None,
            (42.49, -111.5),
        )
        assert text.startswith(
            "OpenNight aurora: 85km NNE 42.490,-111.500 (45min) 62/100. N Utah 15/100. Kp 6.3"
        )
        _one_line(text)

    @pytest.mark.parametrize(
        "minutes,label",
        [(3, "5min"), (44, "45min"), (60, "1h00"), (82, "1h20"), (178, "3h00")],
    )
    def test_drive_time(self, minutes, label):
        assert messages.format_drive(minutes) == label

    def test_long_names_are_trimmed_but_the_essentials_stay(self):
        text = messages.format_reach_alert(
            "Municipality of the District of Saint-Louis-du-Ha! Ha! " * 2,
            SITE_D,
            "Llanfairpwllgwyngyllgogerychwyrndrobwllllantysiliogogogoch, Wales",
            HOME_D,
            200.0,
            "America/Denver",
            (48.0, -68.98),
        )
        _one_line(text)
        assert text.startswith("OpenNight aurora: Municipality of the")
        assert "(3h20) 62%." in text and " 15%." in text

    def test_non_ascii_names(self):
        text = messages.format_reach_alert(
            "Tromsø", SITE_D, "Bodø", HOME_D, 30.0, "Europe/Oslo", (69.65, 18.96)
        )
        _one_line(text)
        assert "Tromso 69.650,18.960 (30min)" in text and "Bodo 15%" in text

    def test_no_name_falls_back_to_coordinates(self):
        text = messages.format_reach_alert(
            "", SITE_D, "", HOME_D, 30.0, None, (42.5, -111.5)
        )
        assert text.startswith(
            "OpenNight aurora: 42.500,-111.500 (30min) 62%. Home 15%."
        )
        assert "48.000,-68.980" in messages.format_reach_alert(
            "x" * 300, SITE_D, "y" * 300, HOME_D, 30.0, "America/Denver", (48.0, -68.98)
        )
        _one_line(text)


# ── Fake Open-Meteo + synthetic OVATION ───────────────────────────────────────


class FakeOpenMeteo:
    """
    Answers the three endpoints reach uses.

    Cloud is 90 % south of CLEAR_NORTH_OF and 0 % north of it; terrain is a flat
    1500 m plateau.
    """

    def __init__(self):
        self.calls: list[tuple[str, int]] = []  # (endpoint, number of coordinates)
        self.fail: set[str] = set()
        self.cloud = lambda lat, lon: 90.0 if lat < CLEAR_NORTH_OF else 0.0
        self.elevation = lambda lat, lon: 1500.0
        self.pwv_mm = 20.0
        self.aod = 0.05
        # OSRM (host osrm.test): the road is ROAD_OFFSET from each site and the
        # drive takes *slow* times the straight-line estimate.
        self.off_road_m = lambda lat, lon: 300.0
        self.slow = 1.0
        self.no_route = lambda lat, lon: False

    def _osrm(self, request: httpx.Request) -> httpx.Response:
        points = [
            (float(lat), float(lon))
            for lon, lat in (
                pair.split(",")
                for pair in request.url.path.rsplit("/", 1)[-1].split(";")
            )
        ]
        self.calls.append(("table", len(points)))
        if "table" in self.fail:
            return httpx.Response(503, text="busy")
        home = points[0]
        return httpx.Response(
            200,
            json={
                "code": "Ok",
                "destinations": [
                    {
                        "location": [lon + ROAD_OFFSET, lat + ROAD_OFFSET],
                        "distance": self.off_road_m(lat, lon),
                    }
                    for lat, lon in points
                ],
                "durations": [
                    [
                        None
                        if self.no_route(lat, lon)
                        else lattice.drive_minutes(
                            lattice.haversine_km(*home, lat, lon)
                        )
                        * 60.0
                        * self.slow
                        for lat, lon in points
                    ]
                ],
            },
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "osrm.test":
            return self._osrm(request)
        endpoint = request.url.path.rsplit("/", 1)[-1]
        lats = [float(v) for v in request.url.params["latitude"].split(",")]
        lons = [float(v) for v in request.url.params["longitude"].split(",")]
        assert len(lats) == len(lons) <= 100
        self.calls.append((endpoint, len(lats)))
        if endpoint in self.fail:
            return httpx.Response(500, text="boom")
        if endpoint == "elevation":
            return httpx.Response(
                200,
                json={
                    "elevation": [
                        self.elevation(a, o) for a, o in zip(lats, lons, strict=True)
                    ]
                },
            )
        day = f"{dt.datetime.now(dt.UTC):%Y-%m-%d}"
        hours = [f"{day}T{h:02d}:00" for h in range(24)]
        if endpoint == "forecast":
            locs = [
                {
                    "hourly": {
                        "time": hours,
                        "cloud_cover": [self.cloud(a, o)] * 24,
                        # The deck is low stratus: the layer model reads the layers, not the total.
                        "cloud_cover_low": [self.cloud(a, o)] * 24,
                        "cloud_cover_mid": [0.0] * 24,
                        "cloud_cover_high": [0.0] * 24,
                        "total_column_integrated_water_vapour": [self.pwv_mm] * 24,
                    }
                }
                for a, o in zip(lats, lons, strict=True)
            ]
        else:
            assert endpoint == "air-quality"
            locs = [
                {"hourly": {"time": hours, "aerosol_optical_depth": [self.aod] * 24}}
                for _ in lats
            ]
        return httpx.Response(200, json=locs if len(locs) > 1 else locs[0])

    def count(self, endpoint: str) -> int:
        return sum(1 for e, _ in self.calls if e == endpoint)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def _set_ovation(monkeypatch, probability: float) -> None:
    """An oval of *probability* poleward of 47 N, in the module cache (no NOAA call)."""
    coords = [
        [lon, lat, probability if lat >= 47 else 0.0]
        for lon in range(360)
        for lat in range(-90, 91)
    ]
    interp = ovation_module._build_interpolator({"coordinates": coords})
    now = dt.datetime.now(dt.UTC)
    monkeypatch.setattr(
        ovation_module, "_cache", (interp, now, now + dt.timedelta(minutes=30), now)
    )


@pytest.fixture()
def world(memory_db, monkeypatch):
    """A storm night in N Utah with home under cloud and clear sky to the north."""
    _set_ovation(monkeypatch, 70.0)
    monkeypatch.setattr(
        reach,
        "fetch_light_pollution",
        lambda lat, lon: LightPollutionResult(bortle=3.0),
    )
    checker = AuroraChecker()
    checker.calibration = None
    meteo = FakeOpenMeteo()

    async def home_result(when=NIGHT, cloud=None):
        """The home point scored through the real assemble path."""
        async with meteo.client() as client:
            ov = await ovation_module.fetch_ovation(client, *HOME)
        cloud = meteo.cloud(*HOME) if cloud is None else cloud
        return checker.assemble(
            *HOME,
            when,
            ov,
            KpResult(kp_index=6.0),
            WeatherResult(cloud, cloud, 0.0, 0.0, 20.0, cloud),
            AODResult(0.05),
            TerrainResult(elevation_m=1500.0, horizon_deg=0.0),
            LightPollutionResult(bortle=3.0),
        )

    def add_sub(**kw):
        kw = {"threshold": 25.0, "max_drive_minutes": 180, **kw}
        sub = Subscription(
            channel="sms",
            recipient=PHONE,
            address="N Utah",
            lat=HOME[0],
            lon=HOME[1],
            elevation_m=1500.0,
            horizon_deg=0.0,
            bortle=3.0,
            **kw,
        )
        memory_db.add(sub)
        memory_db.commit()
        return sub

    async def best(sub, home, **kw):
        async with meteo.client() as client:
            return await reach.best_site(
                memory_db, checker, sub, home, client=client, **kw
            )

    return NS(
        db=memory_db,
        checker=checker,
        meteo=meteo,
        home_result=home_result,
        add_sub=add_sub,
        best=best,
    )


# ── Static factors and per-cycle conditions (batched) ─────────────────────────


class TestSiteData:
    async def test_static_factors_are_fetched_once_in_batches(self, world):
        points = lattice.lattice_points(*HOME, 80.0, 25.0)
        sites = reach.ensure_sites(world.db, points)
        assert len(sites) == len(points) > 20
        assert all(s.bortle == 3.0 and s.elevation_m is None for s in sites)

        async with world.meteo.client() as client:
            await reach.fill_static(client, sites)
            first = world.meteo.count("elevation")
            await reach.fill_static(client, sites)  # nothing left to fetch
        # 5 points per site, 20 sites (100 coordinates) per request.
        assert first == -(-len(sites) // 20) and world.meteo.count("elevation") == first
        assert all(n <= 100 for _, n in world.meteo.calls)
        assert all(s.elevation_m == 1500.0 and s.horizon_deg == 0.0 for s in sites)

        # Rows are reused, not duplicated.
        world.db.commit()
        assert reach.ensure_sites(world.db, points)[0].id == sites[0].id
        assert world.db.query(ReachSite).count() == len(points)

    def test_stored_sites_follow_a_rebuilt_light_pollution_raster(
        self, world, monkeypatch
    ):
        points = lattice.lattice_points(*HOME, 40.0, 25.0)
        reach.ensure_sites(world.db, points)
        world.db.commit()
        monkeypatch.setattr(
            reach,
            "fetch_light_pollution",
            lambda lat, lon: LightPollutionResult(bortle=6.0),
        )
        assert all(s.bortle == 6.0 for s in reach.ensure_sites(world.db, points))

    async def test_poleward_ridge_raises_the_horizon(self, world):
        site = reach.ensure_sites(world.db, lattice.lattice_points(*HOME, 20.0, 25.0))[
            0
        ]
        # 350 m higher everywhere but the site itself: atan(350 / 2000 m) = 9.9 deg.
        world.meteo.elevation = lambda lat, lon: (
            1500.0 if abs(lat - site.lat) < 1e-4 else 1850.0
        )
        async with world.meteo.client() as client:
            await reach.fill_static(client, [site])
        assert site.elevation_m == 1500.0
        assert site.horizon_deg == pytest.approx(9.93, abs=0.05)

    async def test_failed_elevation_batch_is_left_for_next_cycle(self, world):
        sites = reach.ensure_sites(world.db, lattice.lattice_points(*HOME, 40.0, 25.0))
        world.meteo.fail.add("elevation")
        async with world.meteo.client() as client:
            await reach.fill_static(client, sites)
        assert all(s.elevation_m is None for s in sites)

    async def test_conditions_are_batched_and_cached(self, world, monkeypatch):
        sites = reach.ensure_sites(world.db, lattice.lattice_points(*HOME, 100.0, 25.0))
        clock = {"now": 1000.0}
        monkeypatch.setattr(openmeteo.time, "monotonic", lambda: clock["now"])
        async with world.meteo.client() as client:
            got = await reach.fetch_conditions(client, sites)
            assert set(got) == {s.id for s in sites}
            n = len(sites)
            # 100 coordinates per request: two per site for cloud, one for AOD.
            assert world.meteo.count("forecast") == -(-2 * n // 100)
            assert world.meteo.count("air-quality") == -(-n // 100)
            assert sum(c for e, c in world.meteo.calls if e == "forecast") == 2 * n

            south = min(sites, key=lambda s: s.lat)
            north = max(sites, key=lambda s: s.lat)
            assert (
                got[south.id][0].cloud_cover == 90.0
                and got[north.id][0].cloud_cover == 0.0
            )
            assert got[north.id][0].cloud_cover_poleward == 0.0
            assert got[north.id][1].aod == 0.05
            # A site just south of the cloud edge: cloudy overhead, clear toward the pole.
            edge = max(
                (s for s in sites if s.lat < CLEAR_NORTH_OF), key=lambda s: s.lat
            )
            assert (
                got[edge.id][0].cloud_cover == 90.0
                and got[edge.id][0].cloud_cover_poleward == 0.0
            )

            calls = len(world.meteo.calls)
            clock["now"] += 1800
            await reach.fetch_conditions(client, sites)
            assert len(world.meteo.calls) == calls
            clock["now"] += 3600
            await reach.fetch_conditions(client, sites[:3])
            assert world.meteo.calls[calls:] == [("forecast", 6), ("air-quality", 3)]

    async def test_failed_weather_batch_leaves_those_sites_out(self, world):
        sites = reach.ensure_sites(world.db, lattice.lattice_points(*HOME, 40.0, 25.0))
        world.meteo.fail.add("forecast")
        async with world.meteo.client() as client:
            assert await reach.fetch_conditions(client, sites) == {}
        assert world.meteo.count("air-quality") == 0

    async def test_failed_fetch_keeps_the_sites_already_cached(self, world):
        sites = reach.ensure_sites(world.db, lattice.lattice_points(*HOME, 40.0, 25.0))
        async with world.meteo.client() as client:
            await reach.fetch_conditions(client, sites[:2])
            world.meteo.fail.add("forecast")
            got = await reach.fetch_conditions(client, sites)
        assert set(got) == {s.id for s in sites[:2]} and len(sites) > 2


# ── Choosing the site ─────────────────────────────────────────────────────────


class TestBestSite:
    async def test_picks_the_nearest_clear_site_when_home_is_cloudy(self, world):
        sub = world.add_sub()
        home = await world.home_result()
        assert home.score.visibility_score < sub.threshold

        pick = await world.best(sub, home)

        assert pick is not None
        # A low stratus deck blocks the sight line even where the poleward sample
        # is clear, so the winner is the nearest site out from under the deck.
        assert pick.site.lat > CLEAR_NORTH_OF
        assert pick.result.weather.cloud_cover == 0.0
        assert pick.result.weather.cloud_cover_poleward == 0.0
        assert pick.result.score.visibility_score > home.score.visibility_score
        assert pick.drive_minutes == pytest.approx(pick.distance_km * 1.4 / 80 * 60)
        assert pick.drive_minutes <= sub.max_drive_minutes
        assert pick.worth == pytest.approx(
            pick.result.score.visibility_score - 10 * pick.drive_minutes / 60
        )
        assert pick.worth >= sub.threshold
        assert lattice.compass(pick.bearing_deg) in {"N", "NNE", "NNW"}
        # Scored through the same path as a home point (geometry + compute_score).
        # The 70 % oval, dimmed for its low elevation (geometry.low_elevation_attenuation).
        assert 50.0 < pick.result.ovation.visible_probability < 70.0
        assert (
            pick.result.terrain.elevation_m == 1500.0
            and pick.result.light_pollution.bortle == 3.0
        )
        # Static factors are cached on the rows.
        assert (
            world.db.query(ReachSite).filter(ReachSite.elevation_m.is_(None)).count()
            == 0
        )

    async def test_quiet_night_costs_no_weather_requests(self, world, monkeypatch):
        _set_ovation(monkeypatch, 2.0)
        sub = world.add_sub()
        assert await world.best(sub, await world.home_result()) is None
        assert (
            world.meteo.count("forecast") == 0 and world.meteo.count("air-quality") == 0
        )

    async def test_the_database_is_not_locked_while_elevations_are_fetched(self, world):
        connection = world.db.connection().connection.driver_connection
        locked = []

        def elevation(lat, lon):
            # SQLite holds its one write lock from the first insert to the commit.
            locked.append(connection.in_transaction)
            return 1500.0

        world.meteo.elevation = elevation
        await world.best(world.add_sub(), await world.home_result())
        assert locked and not any(locked)

    async def test_static_factors_are_not_refetched_next_cycle(self, world):
        sub = world.add_sub()
        home = await world.home_result()
        await world.best(sub, home)
        elevation_calls = world.meteo.count("elevation")
        weather_calls = world.meteo.count("forecast")
        assert await world.best(sub, home) is not None
        assert world.meteo.count("elevation") == elevation_calls
        assert world.meteo.count("forecast") == weather_calls  # hour cache

    async def test_no_pick_when_home_is_as_good(self, world):
        world.meteo.cloud = lambda lat, lon: (
            0.0
        )  # clear everywhere: nothing gained by driving
        sub = world.add_sub()
        home = await world.home_result()
        assert home.score.visibility_score >= sub.threshold
        assert await world.best(sub, home) is None

    async def test_threshold_rises_with_the_drive(self, world, monkeypatch):
        home = await world.home_result()
        # The best site scores ~42 after a ~1.5 h drive (~16 points of penalty).
        assert await world.best(world.add_sub(threshold=25.0), home) is not None
        assert await world.best(world.add_sub(threshold=35.0), home) is None
        # With no drive penalty the same site clears a threshold of 35.
        monkeypatch.setattr(reach.settings, "reach_penalty_per_hour", 0.0)
        assert await world.best(world.add_sub(threshold=35.0), home) is not None

    async def test_dry_air_does_not_hide_a_site_from_the_clear_sky_screen(self, world):
        # Issue 26: the screen assumed 20 mm of water vapour, so a site in drier
        # air scored above its own "best case" and could be dropped unfetched.
        world.meteo.pwv_mm = 0.0
        world.meteo.aod = 0.0  # the site's real conditions are then the clear sky
        home = await world.home_result()
        pick = await world.best(world.add_sub(threshold=5.0), home)
        assert pick is not None
        # A threshold just under that site's real worth must still pick it.
        again = await world.best(world.add_sub(threshold=pick.worth - 0.5), home)
        assert again is not None
        assert again.site.id == pick.site.id

    async def test_site_beyond_the_drive_limit_is_not_suggested(self, world):
        world.meteo.cloud = lambda lat, lon: 90.0 if lat < 43.0 else 0.0
        home = await world.home_result()
        # The nearest site with a clear poleward view is now ~1.5 h away.
        assert (
            await world.best(world.add_sub(max_drive_minutes=60, threshold=15.0), home)
            is None
        )
        pick = await world.best(
            world.add_sub(max_drive_minutes=180, threshold=15.0), home
        )
        assert 60 < pick.drive_minutes <= 180

    async def test_drive_time_and_where_to_go_come_from_the_road(
        self, world, monkeypatch
    ):
        monkeypatch.setattr(settings, "osrm_url", "http://osrm.test/")
        world.meteo.slow = 1.5
        sub, home = world.add_sub(threshold=15.0), await world.home_result()

        pick = await world.best(sub, home)

        assert pick.drive_minutes == pytest.approx(
            pick.distance_km * 1.4 / 80 * 60 * 1.5
        )
        assert pick.worth == pytest.approx(
            pick.result.score.visibility_score - 10 * pick.drive_minutes / 60
        )
        assert pick.road == pytest.approx(
            (pick.site.lat + ROAD_OFFSET, pick.site.lon + ROAD_OFFSET)
        )
        # Roads are asked about once per process, not every cycle.
        asked = world.meteo.count("table")
        assert asked >= 1
        await world.best(sub, home)
        assert world.meteo.count("table") == asked

    async def test_site_off_the_road_or_too_far_by_road_is_not_suggested(
        self, world, monkeypatch
    ):
        monkeypatch.setattr(settings, "osrm_url", "http://osrm.test")
        sub, home = world.add_sub(threshold=15.0), await world.home_result()
        first = await world.best(sub, home)

        # The winner turns out to be 5 km from any road: the next best is picked.
        roads.reset()
        world.meteo.off_road_m = lambda lat, lon: (
            5000.0 if (lat, lon) == (first.site.lat, first.site.lon) else 300.0
        )
        second = await world.best(sub, home)
        assert second is not None and second.site.id != first.site.id

        # No route to it at all: the same.
        roads.reset()
        world.meteo.off_road_m = lambda lat, lon: 300.0
        world.meteo.no_route = lambda lat, lon: (
            (lat, lon)
            == (
                first.site.lat,
                first.site.lon,
            )
        )
        third = await world.best(sub, home)
        assert third is not None and third.site.id != first.site.id

        # Every drive takes three times the estimate: the clear sites, about
        # 1.5 h away in a straight line, are now past the 3 h limit.
        roads.reset()
        world.meteo.slow = 3.0
        assert await world.best(sub, home) is None

    async def test_failed_road_lookup_falls_back_to_the_estimate(
        self, world, monkeypatch
    ):
        monkeypatch.setattr(settings, "osrm_url", "http://osrm.test")
        world.meteo.fail.add("table")
        sub, home = world.add_sub(), await world.home_result()

        pick = await world.best(sub, home)

        assert pick.road is None
        assert pick.drive_minutes == pytest.approx(pick.distance_km * 1.4 / 80 * 60)
        # Not asked again every cycle.
        await world.best(sub, home)
        assert world.meteo.count("table") == 1

    async def test_reach_off_or_daylight(self, world):
        home = await world.home_result()
        assert await world.best(world.add_sub(max_drive_minutes=None), home) is None
        day = await world.home_result(when=NOON)
        assert day.score.f_dark == 0.0
        assert await world.best(world.add_sub(), day) is None
        assert world.meteo.calls == []

    async def test_weather_fetch_is_capped_to_the_best_candidates(
        self, world, monkeypatch
    ):
        sub = world.add_sub()
        monkeypatch.setattr(reach, "WEATHER_SITES", 7)
        await world.best(sub, await world.home_result())
        assert [n for e, n in world.meteo.calls if e == "forecast"] == [14]

    async def test_open_meteo_failure_means_no_pick_not_an_error(self, world):
        world.meteo.fail.update({"forecast"})
        assert await world.best(world.add_sub(), await world.home_result()) is None


class TestSiteLabel:
    def _pick(self, world):
        site = reach.ensure_sites(world.db, lattice.lattice_points(*HOME, 20.0, 25.0))[
            0
        ]
        return reach.ReachPick(
            site=site,
            result=None,
            distance_km=85.4,
            bearing_deg=20.0,
            drive_minutes=90.0,
            worth=40.0,
        )

    def test_reverse_geocoded_once_then_cached(self, world, monkeypatch):
        calls = []
        monkeypatch.setattr(
            geocoding, "reverse_place", lambda lat, lon: calls.append(1) or "Logan UT"
        )
        pick = self._pick(world)
        assert reach.site_label(pick) == "Logan UT"
        assert reach.site_label(pick) == "Logan UT"
        assert len(calls) == 1 and pick.site.name == "Logan UT"

    def test_falls_back_to_distance_and_direction(self, world, monkeypatch):
        def _down(lat, lon):
            raise OSError("no network")

        monkeypatch.setattr(geocoding, "reverse_place", _down)
        pick = self._pick(world)
        assert reach.site_label(pick) == "85km NNE"
        assert pick.site.name is None  # retried next time

        monkeypatch.setattr(geocoding, "reverse_place", lambda lat, lon: None)
        assert reach.site_label(pick) == "85km NNE"
        assert pick.site.name == ""  # nothing there: don't ask again

    def test_reverse_place_formats_town_and_region(self, monkeypatch):
        raw = {
            "address": {
                "town": "Logan",
                "county": "Cache County",
                "state": "Utah",
                "ISO3166-2-lvl4": "US-UT",
            }
        }
        fake = NS(reverse=lambda *a, **k: NS(raw=raw))
        monkeypatch.setattr(geocoding, "_geolocator", fake)
        assert geocoding.reverse_place(41.74, -111.83) == "Logan UT"
        raw["address"] = {"county": "Finnmark"}
        assert geocoding.reverse_place(70.0, 25.0) == "Finnmark"
        raw["address"] = {"country": "Norway"}
        assert geocoding.reverse_place(70.0, 25.0) is None
        fake.reverse = lambda *a, **k: None
        assert geocoding.reverse_place(0.0, 0.0) is None


# ── The check cycle ───────────────────────────────────────────────────────────


class _Recorder:
    enabled = True

    def __init__(self):
        self.sent = []

    def send(self, recipient, subject, body, stop_url=None):
        self.sent.append((recipient, body))
        return "id-1"


@pytest.fixture()
def cycle(world, monkeypatch):
    """
    cycle.check_all_subscriptions on the world above.

    Home scored by the real assemble path, reach through the fake Open-Meteo, sends
    recorded.
    """
    from opennight import cycle

    rec = _Recorder()
    monkeypatch.setitem(channels._REGISTRY, "sms", rec)
    monkeypatch.setattr(cycle, "checker", world.checker)
    monkeypatch.setattr(geocoding, "reverse_place", lambda lat, lon: "Preston ID")
    real_best_site = reach.best_site

    async def _best_site(db, checker, sub, home):
        async with world.meteo.client() as client:
            return await real_best_site(db, checker, sub, home, client=client)

    monkeypatch.setattr(reach, "best_site", _best_site)

    async def _check(lat, lon, **_):
        return await world.home_result()

    def _db():
        yield world.db

    monkeypatch.setattr(world.checker, "check", _check)
    monkeypatch.setattr(cycle, "get_db", _db)
    monkeypatch.setattr(world.db, "close", lambda: None)
    world.sent = rec.sent
    world.run = cycle.check_all_subscriptions
    return world


class TestCycle:
    async def test_reach_alert_names_the_site_and_logs_its_snapshot(self, cycle):
        sub = cycle.add_sub()
        await cycle.run()

        ((recipient, body),) = cycle.sent
        assert recipient == PHONE
        _one_line(body)
        # Site name, coordinates, drive time and score; then the home score.
        assert body.startswith("OpenNight aurora: Preston ID 42.")
        assert "(1h35) 42/100. N Utah 1/100. Kp 6.0" in body

        home_row, site_row = cycle.db.query(AlertLog).order_by(AlertLog.id).all()
        assert (home_row.site_id, home_row.alerted, home_row.cloud_cover) == (
            None,
            False,
            90.0,
        )
        assert site_row.alerted is True and site_row.subscription_id == sub.id
        assert site_row.site.name == "Preston ID" and site_row.site.lat > HOME[0]
        # What became of the send is on the snapshot the alert was about.
        assert (home_row.delivery_status, site_row.delivery_status) == (None, "sent")
        assert site_row.visibility_score == pytest.approx(42.0, abs=0.5)
        assert site_row.visibility_score > home_row.visibility_score
        assert sub.last_alerted_at is not None

        # Cooldown: the next cycle neither alerts nor scores the sites again.
        calls = len(cycle.meteo.calls)
        await cycle.run()
        assert len(cycle.sent) == 1 and len(cycle.meteo.calls) == calls
        assert cycle.db.query(AlertLog).count() == 3

    async def test_a_failed_reach_write_keeps_the_home_snapshot(self, cycle, locked):
        cycle.add_sub()
        locked("INSERT INTO reach_sites")
        await cycle.run()
        (row,) = cycle.db.query(AlertLog).all()
        assert row.site_id is None and cycle.sent == []

    async def test_the_site_is_read_before_the_thread_that_names_it(
        self, cycle, monkeypatch
    ):
        # A read in that thread would leave the connection with its 30 s lock wait.
        from sqlalchemy import inspect

        unread, real = [], reach.site_label

        def _label(pick):
            unread.append(set(inspect(pick.site).expired_attributes))
            return real(pick)

        monkeypatch.setattr(reach, "site_label", _label)
        cycle.add_sub()
        await cycle.run()
        assert unread == [set()]

    async def test_alert_gives_the_road_point(self, cycle, monkeypatch):
        monkeypatch.setattr(settings, "osrm_url", "http://osrm.test")
        cycle.add_sub()
        await cycle.run()

        ((_, body),) = cycle.sent
        site = cycle.db.query(AlertLog).filter(AlertLog.alerted).one().site
        assert f"{site.lat + ROAD_OFFSET:.3f},{site.lon + ROAD_OFFSET:.3f}" in body
        assert f"{site.lat:.3f},{site.lon:.3f}" not in body

    async def test_failed_send_logs_no_site_snapshot(self, cycle, monkeypatch):
        monkeypatch.setattr(channels, "deliver", lambda *a: channels.Delivery(ok=False))
        sub = cycle.add_sub()
        await cycle.run()
        (row,) = cycle.db.query(AlertLog).all()
        assert row.alerted is False and row.site_id is None
        assert row.delivery_status == "failed"  # the home snapshot is all there is
        assert sub.last_alerted_at is not None

    async def test_reply_labels_the_site(self, cycle):
        sub = cycle.add_sub()
        await cycle.run()
        obs = record_observation(
            cycle.db, saw_aurora=True, recipient=PHONE, source="sms_reply", link="reply"
        )

        site_row = cycle.db.query(AlertLog).filter(AlertLog.site_id.is_not(None)).one()
        assert obs.alert_log_id == site_row.id and obs.subscription_id == sub.id
        assert (obs.lat, obs.lon) == (site_row.site.lat, site_row.site.lon)

        # An unsolicited report still links to the home snapshot, not the site's.
        report = record_observation(
            cycle.db, saw_aurora=False, recipient=PHONE, link="nearest"
        )
        assert report.alert_log.site_id is None and report.lat is None
        assert cycle.db.query(Observation).count() == 2

    async def test_home_alert_when_home_is_clear(self, cycle):
        cycle.meteo.cloud = lambda lat, lon: 0.0
        cycle.add_sub()
        await cycle.run()
        ((_, body),) = cycle.sent
        assert body.startswith("OpenNight aurora alert, N Utah: score 37/100.")
        (row,) = cycle.db.query(AlertLog).all()
        assert row.alerted is True and row.site_id is None

    async def test_subscription_without_reach_is_unchanged(self, cycle):
        cycle.add_sub(max_drive_minutes=None)
        await cycle.run()
        assert cycle.sent == [] and cycle.meteo.calls == []
        (row,) = cycle.db.query(AlertLog).all()
        assert row.alerted is False

    async def test_recipient_cap_covers_reach_alerts(self, cycle):
        reach_sub = cycle.add_sub()
        cycle.add_sub(
            max_drive_minutes=None, threshold=0.5
        )  # qualifies at home with a score of ~1
        await cycle.run()
        # One message: the reach site (worth ~27) beats the cloudy home alert (~1).
        ((_, body),) = cycle.sent
        assert body.startswith("OpenNight aurora: Preston ID")
        alerted = [r for r in cycle.db.query(AlertLog) if r.alerted]
        assert [(r.subscription_id, r.site_id is not None) for r in alerted] == [
            (reach_sub.id, True)
        ]

    async def test_reach_failure_does_not_stop_the_home_check(self, cycle, monkeypatch):
        async def _boom(*a, **k):
            raise RuntimeError("reach broke")

        monkeypatch.setattr(reach, "best_site", _boom)
        cycle.add_sub()
        await cycle.run()
        assert cycle.sent == []
        assert cycle.db.query(AlertLog).count() == 1


# ── API ───────────────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("as_host")
class TestSubscribeApi:
    def test_subscribe_with_max_drive_minutes(self, api):
        resp = api.post(
            "/subscribe",
            json={
                "phone": PHONE,
                "locations": ["41.7,-111.8"],
                "threshold": 30,
                "max_drive_minutes": 120,
            },
        )
        assert resp.status_code == 201
        assert resp.json()[0]["max_drive_minutes"] == 120
        assert api.get(f"/subscriptions/{PHONE}").json()[0]["max_drive_minutes"] == 120

    def test_default_is_no_reach(self, api):
        resp = api.post(
            "/subscribe", json={"phone": PHONE, "locations": ["41.7,-111.8"]}
        )
        assert resp.json()[0]["max_drive_minutes"] is None
        resp = api.post(
            "/subscribe",
            json={"phone": PHONE, "locations": ["41.7,-111.8"], "max_drive_minutes": 0},
        )
        assert resp.json()[0]["max_drive_minutes"] is None

    @pytest.mark.parametrize("minutes", [-10, 241, 100000])
    def test_out_of_range(self, api, minutes):
        resp = api.post(
            "/subscribe",
            json={
                "phone": PHONE,
                "locations": ["41.7,-111.8"],
                "max_drive_minutes": minutes,
            },
        )
        assert resp.status_code == 422
