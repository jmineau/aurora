"""
Tests for the observation backfill importer (opennight.backfill).

Offline: CSV parsing and timezone->UTC resolution (timezonefinder is local data,
no network). The reconstruction fetchers hit the network and are covered by a
manual smoke run, not here.
"""

import csv
import datetime as dt
from pathlib import Path

import pytest

from opennight.backfill import ObsRow, import_row, link_pending, parse_csv, resolve_utc
from opennight.db import AlertLog, Observation


def _write(tmp_path, text):
    p = tmp_path / "obs.csv"
    p.write_text(text, encoding="utf-8")
    return p


class TestParseCsv:
    def test_parses_rows_and_types(self, tmp_path):
        csv = (
            "observed_at_local,lat,lon,place,saw,intensity,notes\n"
            '2026-07-03 23:00,41.68,-112.71,"N Utah",y,3,strong\n'
            '2026-01-13 22:00,,,"Fairbanks, AK",n,0,nothing\n'
        )
        rows = parse_csv(_write(tmp_path, csv))
        assert len(rows) == 2
        assert rows[0] == ObsRow(
            "2026-07-03 23:00", 41.68, -112.71, "N Utah", True, 3, "strong"
        )
        # Blank lat/lon -> None, place kept for geocoding.
        assert rows[1].lat is None and rows[1].place == "Fairbanks, AK"
        assert rows[1].saw is False

    def test_annotated_headers_and_comment_lines(self, tmp_path):
        # A legend comment above the header and inline legends in the header cells
        # must both parse (headers normalise to their leading word).
        csv = (
            "# intensity: 0=none 1=faint 2=glow 3=bright; log the nothing nights too\n"
            "observed_at_local (YYYY-MM-DD HH:MM),lat,lon,place,saw (y/n),intensity (0-3),notes\n"
            "2026-07-03 23:00,41.68,-112.71,,y,3,strong\n"
        )
        rows = parse_csv(_write(tmp_path, csv))
        assert len(rows) == 1
        assert rows[0].saw is True
        assert rows[0].intensity == 3
        assert rows[0].lat == 41.68

    def test_skips_example_and_blank_rows(self, tmp_path):
        csv = (
            "observed_at_local,lat,lon,place,saw,intensity,notes\n"
            "2026-07-03 23:00,41.68,-112.71,,y,3,EXAMPLE row - delete me\n"
            ",,,,,,\n"
            "2026-07-04 22:00,41.68,-112.71,,maybe,,\n"  # unparseable saw -> skip
            "2026-07-05 22:00,41.68,-112.71,,y,2,real\n"
        )
        rows = parse_csv(_write(tmp_path, csv))
        assert len(rows) == 1
        assert rows[0].observed_at_local == "2026-07-05 22:00"

    def test_reads_a_file_with_a_byte_order_mark(self, tmp_path):
        # Excel's "CSV UTF-8" starts with one, which sticks to the header.
        csv = (
            "\ufeffobserved_at_local,lat,lon,place,saw,intensity,notes\n"
            "2026-07-03 23:00,41.68,-112.71,,y,3,strong\n"
        )
        assert len(parse_csv(_write(tmp_path, csv))) == 1

    def test_reads_the_template_saved_again_by_a_spreadsheet_program(self, tmp_path):
        template = Path(__file__).parent.parent / "data" / "observations_template.csv"
        with template.open(newline="", encoding="utf-8") as fh:
            cells = list(csv.reader(fh))
        mine = ["2026-07-03 23:00", "41.68", "-112.71", "", "y", "3", "strong"]
        saved = tmp_path / "obs.csv"
        with saved.open("w", newline="", encoding="utf-8-sig") as fh:
            csv.writer(fh).writerows([*cells, mine])
        # Its first legend line holds a comma and quotes, so it is in quotes now.
        assert saved.read_text(encoding="utf-8-sig").startswith('"# ')
        # The three example rows are skipped, and the header is found.
        assert [(r.lat, r.notes) for r in parse_csv(saved)] == [(41.68, "strong")]

    def test_keeps_a_note_that_holds_the_word_example(self, tmp_path):
        csv = (
            "observed_at_local,lat,lon,place,saw,intensity,notes\n"
            '2026-07-03 23:00,41.68,-112.71,,n,0,"clouds low, for example over Logan"\n'
            "2026-07-04 23:00,41.68,-112.71,,y,3,example row - delete me\n"
        )
        rows = parse_csv(_write(tmp_path, csv))
        assert [r.notes for r in rows] == ["clouds low, for example over Logan"]

    def test_a_number_that_cannot_be_read_costs_only_its_row(self, tmp_path, capsys):
        csv = (
            "observed_at_local,lat,lon,place,saw,intensity,notes\n"
            "2026-07-03 23:00,64.8378N,-147.7164,,y,3,\n"
            "2026-07-04 23:00,64.8378,-147.7164,,y,bright,\n"
            "2026-07-04 23:30,64.8378,-147.7164,,y,inf,\n"
            "2026-07-05 23:00,64.8378,-147.7164,,y,3,\n"
        )
        rows = parse_csv(_write(tmp_path, csv))
        assert [r.observed_at_local for r in rows] == ["2026-07-05 23:00"]
        said = capsys.readouterr().out.splitlines()
        assert len(said) == 3
        assert said[0].startswith("  ERROR on 2026-07-03 23:00: ValueError: ")
        assert "64.8378N" in said[0] and "bright" in said[1]
        assert said[2].startswith("  ERROR on 2026-07-04 23:30: OverflowError: ")


class TestResolveUtc:
    def test_mountain_daylight_time(self):
        # 41.68,-112.71 is America/Denver; July -> MDT (UTC-6).
        # 23:00 local on Jul 3 -> 05:00 UTC on Jul 4.
        when = resolve_utc("2026-07-03 23:00", 41.680567, -112.707793)
        assert when == dt.datetime(2026, 7, 4, 5, 0)
        assert when.tzinfo is None  # naive UTC for the DB

    def test_winter_standard_time(self):
        # Same place in January -> MST (UTC-7).
        when = resolve_utc("2026-01-13 22:00", 41.680567, -112.707793)
        assert when == dt.datetime(2026, 1, 14, 5, 0)


# ── reconstruct_factors (all fetches stubbed — no network) ────────────────────


def _stub_fetches(monkeypatch, weather, *, kp=7.3, horizon=2.0, kp_by_time=None):
    import opennight.backfill as bf
    from opennight.factors.aod import AODResult
    from opennight.factors.terrain import TerrainResult

    async def _weather(client, lat, lon, when):
        return weather

    async def _aod(client, lat, lon, when):
        return AODResult(aod=0.1)

    async def _terrain(client, lat, lon):
        return TerrainResult(elevation_m=1300.0, horizon_deg=horizon)

    async def _kp(client, when):
        return (kp_by_time or {}).get(when, kp)

    monkeypatch.setattr(bf, "fetch_weather_archive", _weather)
    monkeypatch.setattr(bf, "fetch_aod_archive", _aod)
    monkeypatch.setattr(bf, "fetch_terrain", _terrain)
    monkeypatch.setattr(bf, "fetch_kp_archive", _kp)


UTAH = (41.680567, -112.707793)
JULY3 = dt.datetime(2026, 7, 4, 6, 0)


def _reconstruct(weather, monkeypatch, **kw):
    import asyncio

    from opennight.backfill import reconstruct_factors

    _stub_fetches(monkeypatch, weather, **kw)
    return asyncio.run(reconstruct_factors(None, *UTAH, JULY3))


class TestReconstructFactors:
    def test_cirrus_counts_less_than_stratus(self, monkeypatch):
        from opennight.factors.weather import WeatherResult

        cirrus = WeatherResult(80, 0, 0, 80, 12.0, 80, 0, 0, 80)
        stratus = WeatherResult(80, 80, 0, 0, 12.0, 80, 80, 0, 0)
        f_cirrus = _reconstruct(cirrus, monkeypatch)
        f_stratus = _reconstruct(stratus, monkeypatch)
        assert f_cirrus["cloud_cover"] < f_stratus["cloud_cover"]
        assert f_stratus["cloud_cover"] == pytest.approx(80.0, abs=0.1)

    def test_kp_is_no_lower_than_the_block_before(self, monkeypatch):
        # A live check logs the higher of the two (factors.kp); the oval is
        # modelled from the Kp of the hour itself.
        from opennight.factors.weather import WeatherResult

        clear = WeatherResult(0, 0, 0, 0, 12.0, 0, 0, 0, 0)
        before = {JULY3 - dt.timedelta(hours=3): 8.0}
        after_storm = _reconstruct(clear, monkeypatch, kp=3.0, kp_by_time=before)
        steady = _reconstruct(clear, monkeypatch, kp=3.0)
        assert (after_storm["kp_index"], steady["kp_index"]) == (8.0, 3.0)
        assert after_storm["ovation_prob"] == steady["ovation_prob"]
        rising = {JULY3 - dt.timedelta(hours=3): 1.0}
        assert (
            _reconstruct(clear, monkeypatch, kp=3.0, kp_by_time=rising)["kp_index"]
            == 3.0
        )

    def test_storm_is_visible_from_utah(self, monkeypatch):
        from opennight.factors.weather import WeatherResult

        f = _reconstruct(WeatherResult(0, 0, 0, 0, 12.0, 0, 0, 0, 0), monkeypatch)
        assert f["kp_index"] == 7.3
        assert f["ovation_prob"] > 50.0
        assert f["cloud_cover"] == 0.0


class TestImportRow:
    def test_a_row_without_kp_is_not_stored_and_the_next_run_imports_it(
        self, memory_db, monkeypatch
    ):
        import asyncio

        from opennight.factors.weather import WeatherResult

        row = ObsRow("2026-07-04 00:00", *UTAH, None, True, 3, None)
        clear = WeatherResult(0, 0, 0, 0, 6.0, 0, 0, 0, 0)
        # The Kp archive answers None when it is down or does not hold the night.
        _stub_fetches(monkeypatch, clear, kp=None)
        with pytest.raises(ValueError, match="Kp archive"):
            asyncio.run(import_row(memory_db, None, row))
        assert memory_db.query(Observation).count() == 0
        assert memory_db.query(AlertLog).count() == 0

        _stub_fetches(monkeypatch, clear)
        assert asyncio.run(import_row(memory_db, None, row)).startswith("imported")
        assert memory_db.query(AlertLog).one().kp_index == 7.3

    def test_a_row_made_in_daylight_is_refused(self, memory_db, monkeypatch):
        import asyncio

        from opennight.factors.weather import WeatherResult

        _stub_fetches(monkeypatch, WeatherResult(0, 0, 0, 0, 6.0, 0, 0, 0, 0))
        row = ObsRow("2026-07-04 19:00", *UTAH, None, False, 0, None)
        with pytest.raises(ValueError, match="the sun was up"):
            asyncio.run(import_row(memory_db, None, row))
        assert memory_db.query(Observation).count() == 0
        assert memory_db.query(AlertLog).count() == 0


class TestLinkPending:
    """``opennight import --pending``: reports stored without a snapshot get one."""

    def test_links_what_has_a_place_and_leaves_the_rest(self, memory_db, monkeypatch):
        import asyncio

        from opennight.factors.weather import WeatherResult

        _stub_fetches(monkeypatch, WeatherResult(0, 0, 0, 0, 6.0, 0, 0, 0, 0))
        logged = AlertLog(checked_at=JULY3, cloud_cover=80.0)
        memory_db.add(logged)
        memory_db.flush()

        def obs(**kw):
            row = Observation(observed_at=JULY3, saw_aurora=True, **kw)
            memory_db.add(row)
            return row

        away = obs(
            lat=UTAH[0], lon=UTAH[1], recipient="me@example.com", place="Snowville"
        )
        no_place = obs(recipient="me@example.com")  # a reply that found no alert
        linked = obs(lat=UTAH[0], lon=UTAH[1], alert_log_id=logged.id)
        memory_db.commit()

        (line,) = asyncio.run(link_pending(memory_db, None))
        assert line.startswith("linked: no. 1, 2026-07-04 06:00 UTC")
        snapshot = memory_db.get(AlertLog, away.alert_log_id)
        assert snapshot.backfilled and snapshot.subscription_id is None
        assert (snapshot.checked_at, snapshot.kp_index) == (JULY3, 7.3)
        assert (snapshot.cloud_cover, snapshot.elevation_m) == (0.0, 1300.0)
        assert snapshot.ovation_prob > 0
        assert no_place.alert_log_id is None and linked.alert_log_id == logged.id
        # Nothing waits any more: a second run does nothing.
        assert asyncio.run(link_pending(memory_db, None)) == []
        assert memory_db.query(AlertLog).count() == 2

    def test_a_night_the_archive_does_not_hold_yet_keeps_waiting(
        self, memory_db, monkeypatch
    ):
        import asyncio

        import opennight.backfill as bf

        _stub_fetches(monkeypatch, None)

        async def _no_data(client, lat, lon, when):
            raise ValueError("no archived cloud cover for 2026-07-04 06:00 UTC")

        monkeypatch.setattr(bf, "fetch_weather_archive", _no_data)
        row = Observation(observed_at=JULY3, saw_aurora=False, lat=41.7, lon=-112.7)
        memory_db.add(row)
        memory_db.commit()

        (line,) = asyncio.run(link_pending(memory_db, None))
        assert line.startswith("still waiting:") and "no archived cloud cover" in line
        assert row.alert_log_id is None and memory_db.query(AlertLog).count() == 0

    @pytest.mark.parametrize("deleted", [False, True])
    def test_a_report_changed_during_its_look_up_is_not_linked(
        self, memory_db, monkeypatch, deleted
    ):
        import asyncio

        import opennight.backfill as bf
        from opennight.factors.weather import WeatherResult

        _stub_fetches(monkeypatch, WeatherResult(0, 0, 0, 0, 6.0, 0, 0, 0, 0))
        row = Observation(observed_at=JULY3, saw_aurora=False, lat=41.7, lon=-112.7)
        memory_db.add(row)
        memory_db.commit()
        same = memory_db.query(Observation).filter_by(id=row.id)
        answer = bf.fetch_weather_archive

        async def its_member_was_faster(client, lat, lon, when):
            if deleted:
                same.delete(synchronize_session=False)
            else:
                same.update({"lat": 45.9}, synchronize_session=False)
            memory_db.commit()
            return await answer(client, lat, lon, when)

        monkeypatch.setattr(bf, "fetch_weather_archive", its_member_was_faster)
        (line,) = asyncio.run(link_pending(memory_db, None))
        assert line.startswith("still waiting:")
        assert memory_db.query(AlertLog).count() == 0
        assert same.count() == (0 if deleted else 1)

    def test_a_report_deleted_during_another_look_up_is_passed_over(
        self, memory_db, monkeypatch
    ):
        import asyncio

        import opennight.backfill as bf
        from opennight.factors.weather import WeatherResult

        _stub_fetches(monkeypatch, WeatherResult(0, 0, 0, 0, 6.0, 0, 0, 0, 0))
        rows = [
            Observation(observed_at=JULY3, saw_aurora=False, lat=lat, lon=-112.7)
            for lat in (41.7, 42.7, 43.7)
        ]
        memory_db.add_all(rows)
        memory_db.commit()
        second = memory_db.query(Observation).filter_by(id=rows[1].id)
        answer = bf.fetch_weather_archive

        async def deletes_the_second(client, lat, lon, when):
            second.delete(synchronize_session=False)
            memory_db.commit()
            return await answer(client, lat, lon, when)

        monkeypatch.setattr(bf, "fetch_weather_archive", deletes_the_second)
        lines = asyncio.run(link_pending(memory_db, None))
        assert [line.split(":")[0] for line in lines] == ["linked", "linked"]

    def test_a_report_is_not_linked_without_kp_or_in_daylight(
        self, memory_db, monkeypatch
    ):
        import asyncio

        from opennight.factors.weather import WeatherResult

        # The Kp archive answers None when it is down or does not hold the night.
        _stub_fetches(monkeypatch, WeatherResult(0, 0, 0, 0, 6.0, 0, 0, 0, 0), kp=None)
        noon = JULY3.replace(hour=19)
        for when in (JULY3, noon):
            memory_db.add(
                Observation(observed_at=when, saw_aurora=False, lat=41.7, lon=-112.7)
            )
        memory_db.commit()

        for _ in range(2):  # neither is given up on, nor linked
            waiting, sun = asyncio.run(link_pending(memory_db, None))
            assert waiting.startswith("still waiting: no. 1, 2026-07-04 06:00 UTC")
            assert "Kp archive" in waiting
            assert sun.startswith(
                "left out (the sun was up): no. 2, 2026-07-04 19:00 UTC"
            )
        assert memory_db.query(AlertLog).count() == 0
        assert memory_db.query(Observation.alert_log_id).distinct().all() == [(None,)]

    def test_an_archive_that_refuses_is_named_without_the_place(
        self, memory_db, monkeypatch
    ):
        import asyncio

        import httpx

        import opennight.backfill as bf

        async def refused(client, lat, lon, when):
            url = f"https://archive.example.com/v1?latitude={lat}"
            request = httpx.Request("GET", url)
            httpx.Response(429, request=request).raise_for_status()

        _stub_fetches(monkeypatch, None)
        monkeypatch.setattr(bf, "fetch_weather_archive", refused)
        memory_db.add(
            Observation(observed_at=JULY3, saw_aurora=False, lat=41.7, lon=-112.7)
        )
        memory_db.commit()
        assert asyncio.run(link_pending(memory_db, None)) == [
            "still waiting: no. 1, 2026-07-04 06:00 UTC: HTTPStatusError: HTTP 429"
        ]

    def test_the_daily_job_links_a_capped_number_and_never_raises(
        self, memory_db, monkeypatch, caplog
    ):
        import asyncio

        import opennight.backfill as bf
        from opennight.factors.weather import WeatherResult

        _stub_fetches(monkeypatch, WeatherResult(0, 0, 0, 0, 6.0, 0, 0, 0, 0))
        monkeypatch.setattr(bf, "SessionLocal", lambda: memory_db)
        monkeypatch.setattr(bf, "_PER_DAILY_RUN", 2)
        for hour in (4, 5, 6):
            memory_db.add(
                Observation(
                    observed_at=JULY3.replace(hour=hour),
                    saw_aurora=False,
                    lat=41.7,
                    lon=-112.7,
                )
            )
        memory_db.commit()

        with caplog.at_level("INFO", logger="opennight.backfill"):
            asyncio.run(bf.pending_job())
        # The two oldest; the third waits for tomorrow's run.
        # Only this module's lines: another one may warn once per process.
        mine = [r for r in caplog.records if r.name == "opennight.backfill"]
        assert [r.getMessage() for r in mine] == [
            "Waiting report linked: no. 1, 2026-07-04 04:00 UTC",
            "Waiting report linked: no. 2, 2026-07-04 05:00 UTC",
        ]
        waiting = memory_db.query(Observation).filter_by(alert_log_id=None).one()
        assert waiting.observed_at == JULY3

        def broken(*a, **kw):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(bf, "link_pending", broken)
        asyncio.run(bf.pending_job())  # logged, not raised into the scheduler
        assert "database is locked" in caplog.text


class TestLiveAndBackfillAgree:
    """Same raw inputs → same factor values from the live checker and the importer."""

    # At low Kp the best sample for a 300 km layer lies beyond the 110 km horizon.
    @pytest.mark.parametrize("height_km,kp", [(110.0, 6.0), (300.0, 2.0)])
    def test_same_cloud_ovation_and_pwv(self, monkeypatch, height_km, kp):
        import asyncio

        import opennight.checker as live
        from opennight import geometry, kp_oval
        from opennight.cycle import _snapshot
        from opennight.db import Subscription
        from opennight.factors.aod import AODResult
        from opennight.factors.kp import KpResult
        from opennight.factors.ovation import OVATIONResult
        from opennight.factors.terrain import TerrainResult
        from opennight.factors.weather import WeatherResult
        from opennight.score import f_cloud, f_ovation, f_pwv

        monkeypatch.setattr(live.settings, "aurora_emission_km", height_km)
        horizon = 4.0
        # Cirrus overhead, low stratus toward the pole, a real PWV value.
        weather = WeatherResult(70, 0, 10, 65, 9.0, 55, 40, 0, 30)
        back = _reconstruct(weather, monkeypatch, kp=kp, horizon=horizon)

        distances = geometry.sample_distances(height_km * 1000.0)
        profile = kp_oval.modeled_poleward_profile(*UTAH, kp, distances)
        now = dt.datetime.now(dt.UTC)

        async def _ovation(client, lat, lon):
            return OVATIONResult(profile[0][1], now, now, poleward_profile=profile)

        async def _kp(client):
            return KpResult(kp)

        async def _weather(client, lat, lon):
            return weather

        async def _aod(client, lat, lon):
            return AODResult(0.1)

        async def _terrain(client, lat, lon):
            return TerrainResult(elevation_m=1300.0, horizon_deg=horizon)

        monkeypatch.setattr(live, "fetch_ovation", _ovation)
        monkeypatch.setattr(live, "fetch_kp", _kp)
        monkeypatch.setattr(live, "fetch_weather", _weather)
        monkeypatch.setattr(live, "fetch_aod", _aod)
        monkeypatch.setattr(live, "fetch_terrain", _terrain)
        monkeypatch.setattr(
            live.Calibration, "load", classmethod(lambda cls, *a, **k: None)
        )

        result = asyncio.run(live.AuroraChecker().check(*UTAH))

        assert result.ovation.visible_probability == pytest.approx(back["ovation_prob"])
        assert result.score.f_ovation == pytest.approx(f_ovation(back["ovation_prob"]))
        assert result.score.f_cloud == pytest.approx(f_cloud(back["cloud_cover"]))
        assert result.score.f_pwv == pytest.approx(f_pwv(back["pwv_mm"]))
        # What the check cycle logs is the same feature vector, column by column
        # (the moon differs only because the backfill is for another night).
        row = _snapshot(Subscription(id=1), result, alerted=False)
        for column in set(back) - {"moon_illumination"}:
            assert getattr(row, column) == pytest.approx(back[column]), column
        assert row.moon_illumination == result.moon.effective_illumination
        # The mixed cirrus/stratus sky is neither clear nor counted in full.
        assert 0.0 < back["cloud_cover"] < 70.0
