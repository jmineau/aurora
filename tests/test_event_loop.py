"""One visitor's long calculation leaves the event loop free to answer the others."""

import asyncio
import datetime as dt
import threading
import time

import httpx
import numpy as np
import pytest

from opennight.factors import light_pollution
from opennight.public import api as public_api
from opennight.public.common import Budget
from tests.test_comets import A3, kept  # noqa: F401
from tests.test_dashboard import near, web  # noqa: F401


async def longest_stop(app, path: str) -> float:
    """
    Return the longest time the event loop stood still, as a share of the time *path* took.

    The least of three new places: a stop of the code's own comes with each of
    them, a pause of the machine or of Python's garbage collector with one.
    """
    stops: list[float] = []

    async def tick():
        last = time.perf_counter()
        while True:
            await asyncio.sleep(0.001)
            now = time.perf_counter()
            stops.append(now - last)
            last = now

    transport = httpx.ASGITransport(app=app)
    shares = []
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        # What is only read once per process (the time zones' map) is not measured.
        assert (await c.get(f"{path}?lat=41.7&lon=-121.8")).status_code == 200
        ticker = asyncio.create_task(tick())
        # Far apart: a place near an earlier one would find some of its work done.
        for lon in (-111.8, -101.8, -91.8):
            await asyncio.sleep(0.01)
            stops.clear()
            start = time.perf_counter()
            assert (await c.get(f"{path}?lat=41.7&lon={lon}")).status_code == 200
            took = time.perf_counter() - start
            await asyncio.sleep(0.002)  # the stop that was going on at the end
            shares.append(max(stops) / took)
        ticker.cancel()
    return min(shares)


async def test_meteors_lets_other_requests_in(near):  # noqa: F811
    assert await longest_stop(near.app, "/api/public/meteors") < 0.5


async def test_nearby_lets_other_requests_in(near, monkeypatch):  # noqa: F811
    # With a raster the choice of each viewpoint takes its time too.
    grid = np.full((1800, 3600), 4.0, dtype=np.float32)
    monkeypatch.setattr(light_pollution, "_grid", grid)
    monkeypatch.setattr(public_api, "_nearby_budget", Budget(99, 99))
    # About 0.05 as it is; 0.23 or more with a pause or both threads taken out.
    assert await longest_stop(near.app, "/api/public/nearby") < 0.15


@pytest.fixture(params=["meteors", "comets"])
def page(request, near, kept, monkeypatch):  # noqa: F811
    """A page that works out a long report for a place, and the module that does it."""
    kept(A3, at=dt.datetime.now(dt.UTC))
    monkeypatch.setattr(public_api, "_report_lock", asyncio.Lock())
    return request.param, getattr(public_api, f"{request.param}_module")


async def test_requests_for_one_new_place_share_a_report(near, page, monkeypatch):  # noqa: F811
    name, module = page
    report, made = module.report, []

    def counted(*args):
        made.append(args)
        return report(*args)

    monkeypatch.setattr(module, "report", counted)
    transport = httpx.ASGITransport(app=near.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        answers = await asyncio.gather(
            *(c.get(f"/api/public/{name}?lat=41&lon=-111") for _ in range(3))
        )
    assert [r.status_code for r in answers] == [200] * 3 and len(made) == 1


async def test_one_report_at_a_time_of_both_pages(near, kept, monkeypatch):  # noqa: F811
    kept(A3, at=dt.datetime.now(dt.UTC))
    monkeypatch.setattr(public_api, "_report_lock", asyncio.Lock())
    running = threading.Semaphore(1)

    def alone(report):
        def one(*args):
            assert running.acquire(blocking=False), "two reports at once"
            try:
                time.sleep(0.01)  # let the other request in
                return report(*args)
            finally:
                running.release()

        return one

    for module in (public_api.meteors_module, public_api.comets_module):
        monkeypatch.setattr(module, "report", alone(module.report))
    transport = httpx.ASGITransport(app=near.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        answers = await asyncio.gather(
            *(
                c.get(f"/api/public/{page}?lat=4{i}&lon=-111")
                for page in ("meteors", "comets")
                for i in range(3)
            )
        )
    assert [r.status_code for r in answers] == [200] * 6
