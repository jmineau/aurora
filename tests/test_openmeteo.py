"""The shared Open-Meteo forecast cache and the batched fetch of a check cycle (no network)."""

import datetime as dt

import httpx
import pytest

from opennight import openmeteo
from opennight.checker import AuroraChecker
from opennight.factors import aod, weather

UTC = dt.UTC


class Meteo:
    """Answers forecast and air-quality requests with three days of hourly values."""

    def __init__(self):
        self.requests: list[tuple[str, int]] = []  # (endpoint, coordinates)
        self.fail = False
        self.cloud = 40.0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.rsplit("/", 1)[-1]
        n = len(request.url.params["latitude"].split(","))
        assert n <= 100 and request.url.params["forecast_days"] == "3"
        self.requests.append((endpoint, n))
        if self.fail:
            return httpx.Response(503, text="down")
        day = dt.datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        times = [
            (day + dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(72)
        ]
        names = request.url.params["hourly"].split(",")
        loc = {
            "hourly": {"time": times}
            | {name: [self.cloud if "cloud" in name else 0.07] * 72 for name in names}
        }
        return httpx.Response(200, json=[loc] * n if n > 1 else loc)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


@pytest.fixture
def meteo():
    return Meteo()


@pytest.fixture
def clock(monkeypatch):
    t = {"now": 1000.0}
    monkeypatch.setattr(openmeteo.time, "monotonic", lambda: t["now"])
    return t


SUBS = [(40.0 + i * 0.5, -111.0) for i in range(60)]


class TestHourlyCache:
    async def test_many_subscriptions_cost_two_weather_requests_and_one_aod(
        self, meteo
    ):
        async with meteo.client() as client:
            await weather.prefetch(client, SUBS)
            await aod.prefetch(client, SUBS)
            # Overhead + poleward for 60 points = 120 coordinates: two requests of <= 100.
            assert meteo.requests == [
                ("forecast", 100),
                ("forecast", 20),
                ("air-quality", 60),
            ]
            for lat, lon in SUBS:
                w = await weather.fetch_weather(client, lat, lon)
                a = await aod.fetch_aod(client, lat, lon)
                assert (w.cloud_cover, w.cloud_cover_poleward, a.aod) == (
                    40.0,
                    40.0,
                    0.07,
                )
            assert len(meteo.requests) == 3  # every check was a cache read

    async def test_reused_for_the_ttl_then_refetched(self, meteo, clock):
        async with meteo.client() as client:
            await weather.fetch_weather(client, 41.0, -111.0)
            clock["now"] += openmeteo.FORECAST_TTL_S - 60
            await weather.fetch_weather(client, 41.0, -111.0)
            assert len(meteo.requests) == 1
            clock["now"] += 120
            meteo.cloud = 5.0
            assert (
                await weather.fetch_weather(client, 41.0, -111.0)
            ).cloud_cover == 5.0
            assert len(meteo.requests) == 2

    async def test_only_stale_points_are_fetched(self, meteo):
        async with meteo.client() as client:
            await aod.prefetch(client, SUBS[:10])
            await aod.prefetch(client, SUBS[:12])
            assert meteo.requests == [("air-quality", 10), ("air-quality", 2)]

    async def test_failed_refresh_falls_back_to_the_older_forecast(self, meteo, clock):
        async with meteo.client() as client:
            await weather.fetch_weather(client, 41.0, -111.0)
            clock["now"] += openmeteo.FORECAST_TTL_S + 1
            meteo.fail = True
            assert (
                await weather.fetch_weather(client, 41.0, -111.0)
            ).cloud_cover == 40.0

    async def test_one_failed_request_ends_the_asking_for_that_call(self, meteo, clock):
        """Open-Meteo hangs: a timeout for every hundred points would hold up a cycle."""
        many = [(20.0 + i * 0.1, -111.0) for i in range(250)]
        async with meteo.client() as client:
            await aod.prefetch(client, many)
            assert len(meteo.requests) == 3
            clock["now"] += openmeteo.FORECAST_TTL_S + 1
            meteo.fail = True
            await aod.prefetch(client, many)  # the older forecasts stand in
            assert len(meteo.requests) == 4
            # A request with a point that no forecast stands in for is still sent.
            clock["now"] += openmeteo.RETRY_AFTER_S + 1
            with pytest.raises(httpx.HTTPStatusError):
                await aod.prefetch(client, [*many, (10.0, -111.0)])
            assert meteo.requests[4:] == [("air-quality", 100), ("air-quality", 51)]

    async def test_failed_refresh_waits_before_asking_again(self, meteo, clock):
        """Every check of a cycle asks: one failed request answers them all."""
        async with meteo.client() as client:
            await weather.fetch_weather(client, 41.0, -111.0)
            clock["now"] += openmeteo.FORECAST_TTL_S + 1
            meteo.fail = True
            for _ in range(10):
                w = await weather.fetch_weather(client, 41.0, -111.0)
                assert w.cloud_cover == 40.0
            assert len(meteo.requests) == 2
            # A place with nothing held is still asked for, and only that place.
            meteo.fail, meteo.cloud = False, 5.0
            old, new = await weather.fetch_overhead(
                client, [(41.0, -111.0), (30.0, -90.0)]
            )
            assert (old.cloud_cover, new.cloud_cover) == (40.0, 5.0)
            assert meteo.requests[2:] == [("forecast", 1)]
            clock["now"] += openmeteo.RETRY_AFTER_S
            w = await weather.fetch_weather(client, 41.0, -111.0)
            assert w.cloud_cover == 5.0

    async def test_the_wait_never_serves_a_forecast_past_the_stale_limit(
        self, meteo, clock
    ):
        near, far = (41.0, -111.0), (30.0, -90.0)
        async with meteo.client() as client:
            await weather.fetch_weather(client, *far)
            clock["now"] += openmeteo.STALE_LIMIT_S - 1800
            await weather.fetch_weather(client, *near)
            clock["now"] += openmeteo.FORECAST_TTL_S + 1
            meteo.fail = True
            await weather.fetch_weather(client, *near)  # fails: the wait begins
            # The other place's forecast is over 6 h old by now, wait or not.
            with pytest.raises(httpx.HTTPStatusError):
                await weather.fetch_weather(client, *far)

    async def test_failed_refresh_does_not_use_a_forecast_hours_old(self, meteo, clock):
        async with meteo.client() as client:
            await weather.fetch_weather(client, 41.0, -111.0)
            clock["now"] += 7 * 3600
            meteo.fail = True
            with pytest.raises(httpx.HTTPStatusError):
                await weather.fetch_weather(client, 41.0, -111.0)

    async def test_an_answer_without_hours_is_not_cached(self):
        empty = httpx.MockTransport(
            lambda r: httpx.Response(200, json={"hourly": {"time": []}})
        )
        async with httpx.AsyncClient(transport=empty) as client:
            with pytest.raises(ValueError, match="incomplete"):
                await aod.fetch_aod(client, 41.0, -111.0)
        assert aod.cached_aod(41.0, -111.0) is None

    async def test_an_answer_missing_a_variable_is_not_cached(self, meteo):
        """Kept, it would fail every check until the TTL ends; PWV has a default."""
        drop = {"cloud_cover_low"}

        def handler(request):
            loc = meteo(request).json()
            for name in drop:
                del loc["hourly"][name]
            return httpx.Response(200, json=loc)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(ValueError, match="incomplete"):
                await weather.fetch_overhead(client, SUBS[:1])
            drop.clear()
            drop.add(weather._PWV_VAR)
            (w,) = await weather.fetch_overhead(client, SUBS[:1])
        assert w.low_cloud == 40.0 and w.pwv_mm == weather._DEFAULT_PWV_MM

    async def test_failure_with_nothing_cached_raises(self, meteo):
        meteo.fail = True
        async with meteo.client() as client:
            with pytest.raises(httpx.HTTPStatusError):
                await weather.fetch_weather(client, 41.0, -111.0)

    async def test_cache_is_bounded(self, meteo, monkeypatch):
        monkeypatch.setattr(openmeteo, "_CACHE_MAX", 5)
        async with meteo.client() as client:
            await aod.prefetch(client, SUBS[:20])
        assert len(aod._forecasts._data) == 5


def test_hour_index_reads_the_utc_hour():
    times = [f"2026-12-10T{h:02d}:00" for h in range(24)]
    mst = dt.timezone(dt.timedelta(hours=-7))
    assert (
        openmeteo.hour_index(times, dt.datetime(2026, 12, 10, 1, 40, tzinfo=mst)) == 8
    )
    assert openmeteo.hour_index(times, dt.datetime(2026, 12, 10, 8, 40)) == 8
    assert openmeteo.hour_index(times, dt.datetime(2026, 12, 9, tzinfo=UTC)) == 0


class TestCycleBatches:
    async def test_checker_prefetch_then_checks_read_the_cache(
        self, meteo, monkeypatch
    ):
        monkeypatch.setattr(openmeteo, "client", meteo.client)
        await AuroraChecker().prefetch(SUBS[:3])
        assert meteo.requests == [("forecast", 6), ("air-quality", 3)]
        await AuroraChecker().prefetch(SUBS[:3])
        assert len(meteo.requests) == 2

    async def test_cycle_prefetches_every_subscription_once(
        self, memory_db, monkeypatch
    ):
        from opennight import cycle
        from opennight.db import Subscription
        from tests.test_check_cycle import FakeResult

        seen = []

        async def _prefetch(points):
            seen.append(points)
            raise httpx.ConnectError("down")  # a failed batch must not stop the cycle

        async def _check(lat, lon, **_):
            return FakeResult(0.0)

        def _db():
            yield memory_db

        for lat in (40.0, 41.0):
            memory_db.add(
                Subscription(
                    channel="sms",
                    recipient="+15551234567",
                    address="x",
                    lat=lat,
                    lon=-111.0,
                    threshold=30,
                    elevation_m=1,
                    horizon_deg=1,
                    bortle=2,
                )
            )
        memory_db.commit()
        monkeypatch.setattr(cycle.checker, "prefetch", _prefetch)
        monkeypatch.setattr(cycle.checker, "check", _check)
        monkeypatch.setattr(cycle, "get_db", _db)
        monkeypatch.setattr(memory_db, "close", lambda: None)
        await cycle.check_all_subscriptions()
        assert seen == [[(40.0, -111.0), (41.0, -111.0)]]
        from opennight.db import AlertLog

        assert memory_db.query(AlertLog).count() == 2


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(400, json={"reason": "out of allowed range"}),
        httpx.Response(
            200,
            json={"hourly": {"time": ["1950-03-01T05:00"], aod._HOURLY_VARS: [None]}},
        ),
    ],
)
async def test_a_night_the_aerosol_archive_does_not_hold_gets_the_background(
    answer,
):
    """Old reports depend on it: without the fallback they would wait for ever."""
    transport = httpx.MockTransport(lambda request: answer)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await aod.fetch_aod_archive(
            client, 41.0, -111.0, dt.datetime(1950, 3, 1, 5)
        )
    assert result.aod == aod._DEFAULT_AOD


async def test_a_request_that_was_never_sent_is_not_counted_for_the_day():
    """Hours without a connection must not use up the day's public searches."""

    def no_route(request):
        raise httpx.ConnectError("no route to host", request=request)

    def no_answer(request):
        raise httpx.ReadTimeout("no answer", request=request)

    for upstream, counted in (
        (no_route, 0),
        (no_answer, 60),  # it was sent: Open-Meteo may have counted it
        (lambda request: httpx.Response(503), 60),
    ):
        openmeteo.reset()
        client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        with pytest.raises(httpx.HTTPError):
            await openmeteo.get(client, "https://api.test/v1/forecast", {}, 60)
        assert sum(cost for _, cost in openmeteo._day) == counted
        # The minute's count keeps all three: it paces the next try.
        assert sum(cost for _, cost in openmeteo._spent["api.test"]) == 60


async def test_the_day_counts_every_host_and_forgets_after_24_hours(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(openmeteo.time, "monotonic", lambda: now)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    )
    day = 86_400
    assert openmeteo.wait_below(1, day) is None
    await openmeteo.get(client, "https://api.test/v1/forecast", {}, 60)
    now += 3600
    await openmeteo.get(client, "https://air.test/v1/air-quality", {}, 40)
    assert openmeteo.wait_below(101, day) is None
    assert (
        openmeteo.wait_below(100, day) == 86_400 - 3600 + 1
    )  # until the first is a day old
    assert openmeteo.wait_below(40, day) == 86_400 + 1  # both have to go
    assert openmeteo.wait_below(41, 3600) is None  # the last hour holds the 40 only
    assert openmeteo.wait_below(40, 3600) == 3601
    now += 86_400 - 3600
    assert (
        openmeteo.wait_below(100, day) is None
        and openmeteo.wait_below(40, day) is not None
    )
    now += 3600
    assert openmeteo.wait_below(1, day) is None and not openmeteo._day
