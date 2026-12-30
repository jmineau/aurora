"""
The GFS file reader, its cache, and the map cells made from it.

``data/gfs_sample.grib2`` is a file as NOMADS sent it: 36-38 N, 123-121 W, the
forecast for 2026-12-30 02:00 UTC of the run of 2026-12-29 18:00.
"""

import datetime as dt
from pathlib import Path

import httpx
import numpy as np
import pytest

from opennight import openmeteo
from opennight.factors import gfs
from opennight.public import grid

SAMPLE = (Path(__file__).parent / "data" / "gfs_sample.grib2").read_bytes()
BOX = (36.0, 38.0, -123.0, -121.0)
SPEC = grid.GridSpec(36.0, 38.0, 1.0, -123.0, -121.0, 1.0)  # 2 x 2 cells


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    monkeypatch.setattr(gfs, "_cache", None)


def set_now(monkeypatch, when: dt.datetime) -> None:
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return when

    monkeypatch.setattr(gfs.dt, "datetime", Clock)


NOW = dt.datetime(2026, 12, 30, 2, 40, tzinfo=dt.UTC)


class TestDecode:
    def test_reads_a_file_from_noaa(self):
        """Checked against Open-Meteo's copy of GFS at three nodes when it was saved."""
        f = gfs.decode(SAMPLE, NOW)
        assert f.lats.tolist() == [36 + i / 4 for i in range(9)]
        assert f.lons.tolist() == [237 + i / 4 for i in range(9)]
        # 36 N 123 W (sea), 37 N 122 W (Santa Cruz Mountains), 38 N 121 W.
        at = ([0, 4, 8], [0, 4, 8])
        assert f.pwv_mm[at] == pytest.approx([27.99, 24.95, 24.22], abs=0.01)
        assert f.terrain_m[at] == pytest.approx([0.06, 171.42, 56.06], abs=0.01)
        assert f.cloud_cover[at] == pytest.approx(100.0)
        assert 0 <= f.low_cloud.min() < 20 < 99 < f.low_cloud.max() < 100.01

    @pytest.mark.parametrize("data", [b"", b"<html>", SAMPLE[:-300], SAMPLE[:200]])
    def test_an_incomplete_file_is_an_error(self, data):
        with pytest.raises(ValueError):
            gfs.decode(data, NOW)

    def test_another_packing_is_refused(self):
        """A bitmap would shift every value after the first gap."""
        # Section 6 is 6 bytes long; its last byte says 255 for "no bitmap".
        with pytest.raises(ValueError, match="packed"):
            gfs.decode(
                SAMPLE.replace(
                    b"\x00\x00\x00\x06\x06\xff", b"\x00\x00\x00\x06\x06\x00"
                ),
                NOW,
            )


class TestFetch:
    def _client(self, handler):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def test_one_download_an_hour(self, monkeypatch):
        seen = []

        def handler(request):
            seen.append(request.url.params)
            return httpx.Response(200, content=SAMPLE)

        set_now(monkeypatch, NOW)
        async with self._client(handler) as client:
            await gfs.fetch_gfs(client, BOX)
            await gfs.fetch_gfs(client, BOX)
            assert len(seen) == 1
            # 02:40 less the 4 h a run takes to come out: the 18:00 run, 8 h ahead.
            assert seen[0]["dir"] == "/gfs.20261229/18/atmos"
            assert seen[0]["file"] == "gfs.t18z.pgrb2.0p25.f008"
            assert (seen[0]["leftlon"], seen[0]["toplat"]) == ("-123", "38")
            set_now(monkeypatch, NOW + dt.timedelta(minutes=30))
            await gfs.fetch_gfs(client, BOX)
        assert len(seen) == 2 and seen[1]["file"].endswith("f009")

    async def test_a_late_run_falls_back_to_the_one_before(self, monkeypatch):
        def handler(request):
            if request.url.params["dir"] == "/gfs.20261229/18/atmos":
                return httpx.Response(404)
            assert request.url.params["dir"] == "/gfs.20261229/12/atmos"
            assert request.url.params["file"].endswith("f014")
            return httpx.Response(200, content=SAMPLE)

        set_now(monkeypatch, NOW)
        async with self._client(handler) as client:
            assert (await gfs.fetch_gfs(client, BOX)).lats.size == 9

    async def test_an_outage_uses_the_last_file_for_six_hours(self, monkeypatch):
        up = [True]

        def handler(request):
            # NOMADS answers some bad requests with 200 and nothing.
            return httpx.Response(200, content=SAMPLE if up[0] else b"")

        async with self._client(handler) as client:
            set_now(monkeypatch, NOW)
            first = await gfs.fetch_gfs(client, BOX)
            up[0] = False
            set_now(monkeypatch, NOW + dt.timedelta(hours=5))
            assert await gfs.fetch_gfs(client, BOX) is first
            with pytest.raises(ValueError):  # another area has no last file
                await gfs.fetch_gfs(client, (50.0, 60.0, -10.0, 10.0))
            set_now(monkeypatch, NOW + dt.timedelta(hours=6))
            with pytest.raises(ValueError):
                await gfs.fetch_gfs(client, BOX)


class TestCells:
    @pytest.fixture
    def client(self):
        self.aod_points = []
        self.haze_down = False
        # As Open-Meteo answers: three days of hours from midnight.
        day = dt.datetime.now(dt.UTC).replace(hour=0, minute=0)
        hours = [f"{day + dt.timedelta(hours=h):%Y-%m-%dT%H:00}" for h in range(72)]

        def handler(request):
            if request.url.host == "nomads.ncep.noaa.gov":
                return httpx.Response(200, content=SAMPLE)
            lats = request.url.params["latitude"].split(",")
            self.aod_points += lats
            if self.haze_down:
                return httpx.Response(429, text="Daily API request limit exceeded.")
            return httpx.Response(
                200,
                json=[
                    {
                        "hourly": {
                            "time": hours,
                            "aerosol_optical_depth": [float(la) / 100] * 72,
                        }
                    }
                    for la in lats
                ],
            )

        openmeteo.reset()
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def test_a_cell_is_the_mean_of_the_forecast_in_it(self, client):
        async with client:
            w = await grid.fetch_cell_weather(client, SPEC)
        f = gfs.decode(SAMPLE, NOW)
        # South-west cell: 36-37 N, 123-122 W, five nodes a side.
        assert w.weather[0].pwv_mm == pytest.approx(f.pwv_mm[:5, :5].mean())
        assert w.weather[3].high_cloud == pytest.approx(f.high_cloud[4:, 4:].mean())
        assert w.elevation_m[1] == pytest.approx(f.terrain_m[:5, 4:].mean())
        assert len(w.weather) == len(w.aod) == len(w.elevation_m) == 4

    @pytest.mark.parametrize("step", [1.0, 0.1])
    def test_every_cell_has_a_node(self, step):
        cells = np.arange(-1.45, 1.5, step)  # across Greenwich
        nodes = np.array([358.0 + i / 4 for i in range(17)])  # 358 ... 362
        w = grid._cell_mean_weights(cells, step, nodes)
        assert np.allclose(w.sum(axis=1), 1.0)
        assert abs(w @ (nodes - 360.0) - cells).max() <= 0.125

    async def test_haze_is_asked_for_at_coarse_points_and_interpolated(self, client):
        """Every point costs one of Open-Meteo's free calls."""
        spec = grid.GridSpec(30.0, 40.0, 1.0, -120.0, -110.0, 1.0)
        async with client:
            aod = await grid._cell_aod(client, spec)
        assert len(self.aod_points) == 4 * 2  # 2.5 x 5 degrees
        by_lat = np.array(aod).reshape(10, 10)
        assert (by_lat == by_lat[:, :1]).all()
        # The fake haze is latitude / 100; past the outermost points it is held.
        assert by_lat[4, 0] == pytest.approx(0.345)
        assert by_lat[0, 0] == pytest.approx(0.3125)

    @pytest.mark.parametrize(
        "box",
        [
            (27.5, 70.0, 1.0, -167.5, -52.5, 1.0),
            (0.0, 90.0, 2.0, -180.0, 180.0, 3.0),
            (-90.0, 90.0, 2.5, -180.0, 180.0, 5.0),
        ],
    )
    async def test_a_large_box_does_not_ask_for_more_haze(self, client, box):
        async with client:
            await grid._cell_aod(client, grid.GridSpec(*box))
        assert 300 < len(self.aod_points) < 450

    async def test_haze_is_kept_for_six_hours(self, client, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(openmeteo.time, "monotonic", lambda: clock[0])
        async with client:
            await grid._cell_aod(client, SPEC)
            asked = len(self.aod_points)
            clock[0] += 5 * 3600
            await grid._cell_aod(client, SPEC)
            assert len(self.aod_points) == asked
            clock[0] += 3600 + 1
            await grid._cell_aod(client, SPEC)
        assert len(self.aod_points) == 2 * asked

    async def test_a_failed_haze_refresh_uses_the_older_forecast_for_a_day(
        self, client, monkeypatch
    ):
        """Without it every build fails, and the map keeps its old aurora and cloud too."""
        clock = [1000.0]
        monkeypatch.setattr(openmeteo.time, "monotonic", lambda: clock[0])
        async with client:
            first = await grid.fetch_cell_weather(client, SPEC)
            self.haze_down = True
            clock[0] += grid.AOD_REFRESH_S + 60  # the refresh is due, and fails
            assert (await grid.fetch_cell_weather(client, SPEC)).aod == first.aod
            clock[0] = 1000.0 + grid.AOD_STALE_LIMIT_S + 60
            with pytest.raises(httpx.HTTPStatusError):
                await grid.fetch_cell_weather(client, SPEC)
