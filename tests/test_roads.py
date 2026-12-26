"""
Road data for reach sites (roads.py): the OSRM table request and its answer.

How reach uses the answer is in test_reach.py.
"""

import httpx
import pytest

from aurora import roads
from aurora.config import settings

HOME = (40.76, -111.89)


@pytest.fixture(autouse=True)
def _osrm(monkeypatch):
    monkeypatch.setattr(settings, "osrm_url", "http://osrm.test")
    monkeypatch.setattr(roads, "_PAUSE_S", 0.0)


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_table_answer_is_read_per_site():
    def handler(request):
        assert (
            request.url.path
            == "/table/v1/driving/-111.89000,40.76000;-113.06000,40.92000;-112.56000,41.14000"
        )
        assert request.url.params["sources"] == "0"
        return httpx.Response(
            200,
            json={
                "code": "Ok",
                # As the demo server answers: [lon, lat], metres, seconds; null = no route.
                "destinations": [
                    {"location": [-111.89, 40.76], "distance": 4.0, "name": "State St"},
                    {"location": [-113.072, 40.9248], "distance": 894.3, "name": ""},
                    {"location": [-112.48, 41.09], "distance": 9200.0, "name": ""},
                ],
                "durations": [[0, 7344.6, None]],
            },
        )

    async with _client(handler) as client:
        desert, lake = await roads.fetch_roads(
            client, HOME, [(40.92, -113.06), (41.14, -112.56)]
        )

    assert (desert.lat, desert.lon) == (40.9248, -113.072)
    assert desert.off_road_km == pytest.approx(0.894, abs=0.001)
    assert desert.drive_minutes == pytest.approx(122.4, abs=0.1)
    assert lake.off_road_km == pytest.approx(9.2) and lake.drive_minutes is None


async def test_many_sites_are_asked_about_in_several_requests():
    sizes = []

    def handler(request):
        pairs = request.url.path.rsplit("/", 1)[-1].split(";")
        sizes.append(len(pairs))
        return httpx.Response(
            200,
            json={
                "destinations": [
                    {"location": [float(v) for v in pair.split(",")], "distance": 0.0}
                    for pair in pairs
                ],
                "durations": [[60.0 * i for i in range(len(pairs))]],
            },
        )

    points = [(40.0 + i / 1000, -112.0) for i in range(160)]
    async with _client(handler) as client:
        found = await roads.fetch_roads(client, HOME, points)

    assert sizes == [76, 76, 11]  # home leads every request
    assert [r.lat for r in found] == pytest.approx([lat for lat, _ in points])


async def test_lookup_is_off_without_a_server(monkeypatch):
    monkeypatch.setattr(settings, "osrm_url", "")

    def handler(request):
        raise AssertionError("no request expected")

    async with _client(handler) as client:
        assert await roads.lookup(client, HOME, {"a": (40.92, -113.06)}) == {}


async def test_malformed_answer_is_a_failed_lookup_not_an_error():
    async with _client(
        lambda request: httpx.Response(200, json={"code": "Ok"})
    ) as client:
        assert await roads.lookup(client, HOME, {"a": (40.92, -113.06)}) == {}
