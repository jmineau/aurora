"""One visitor's long calculation leaves the event loop free to answer the others."""

import asyncio
import threading
import time

import httpx

from opennight.public import api as public_api
from tests.test_dashboard import near, web  # noqa: F401


async def longest_stop(app, path: str) -> float:
    """Return the longest time the event loop stood still, as a share of the time *path* took."""
    stops: list[float] = []

    async def tick():
        last = time.perf_counter()
        while True:
            await asyncio.sleep(0.001)
            now = time.perf_counter()
            stops.append(now - last)
            last = now

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        # What is only read once per process (the time zones' map) is not measured.
        other = "?lat=44.7&lon=-111.8"
        assert (await c.get(path + other)).status_code == 200
        ticker = asyncio.create_task(tick())
        await asyncio.sleep(0.01)
        stops.clear()
        start = time.perf_counter()
        assert (await c.get(path + "?lat=41.7&lon=-111.8")).status_code == 200
        took = time.perf_counter() - start
        await asyncio.sleep(0.002)  # the stop that was going on at the end
        ticker.cancel()
    return max(stops) / took


async def test_meteors_lets_other_requests_in(near):  # noqa: F811
    assert await longest_stop(near.app, "/api/public/meteors") < 0.5


async def test_nearby_lets_other_requests_in(near):  # noqa: F811
    assert await longest_stop(near.app, "/api/public/nearby") < 0.5


async def test_one_meteor_report_at_a_time(near, monkeypatch):  # noqa: F811
    report = public_api.meteors_module.report
    running = threading.Semaphore(1)

    def alone(*args):
        assert running.acquire(blocking=False), "two reports at once"
        try:
            time.sleep(0.01)  # let the other requests in
            return report(*args)
        finally:
            running.release()

    monkeypatch.setattr(public_api.meteors_module, "report", alone)
    monkeypatch.setattr(public_api, "_meteors_lock", asyncio.Lock())
    transport = httpx.ASGITransport(app=near.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        answers = await asyncio.gather(
            *(c.get(f"/api/public/meteors?lat=4{i}&lon=-111") for i in range(3))
        )
    assert [r.status_code for r in answers] == [200] * 3
