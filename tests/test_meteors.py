"""Meteor showers: the calculation against published cases, its edge cases, and the public endpoint."""

import datetime as dt
import re
import time

import numpy as np
import pytest

from opennight.factors import light_pollution
from opennight.public import api as public_api
from opennight.public import common, meteors
from tests.test_dashboard import web  # noqa: F401 - shared fixture

UTC = dt.UTC
SHOWER = {s.code: s for s in meteors.SHOWERS}
SLC = (40.8, -111.9)
SYDNEY = (-33.9, 151.2)


def report(place, now, bortle=1.0, **kw):
    return meteors.report(*place, now, bortle, **kw)


def of(rep, code):
    return next(s for s in rep.showers if s.code == code)


def dark_sky(when, lm=6.5, cloud=None):
    """A moonless night sky of limiting magnitude *lm* at *when*."""
    return meteors.Sky(
        time=when,
        sun_alt=-40.0,
        moon_alt=-20.0,
        moon_lit=0.0,
        cloud=cloud,
        sun_lon=meteors.solar_longitude(when),
        lm_site=lm,
        lm_moon=lm,
        lm=lm,
    )


def overhead(shower, when):
    """A place where the shower's radiant is within a degree of the zenith at *when*."""
    lon = max(
        range(-180, 180),
        key=lambda x: meteors.radiant_position(shower, shower.dec, x, when)[0],
    )
    return shower.dec, lon


def test_the_shower_table_is_the_imo_working_list():
    """IMO 2026 Meteor Shower Calendar, table 5, copied a second time."""
    assert [
        (s.code, s.start, s.end, s.peak_lon, s.ra, s.dec, s.speed, s.r, s.zhr)
        for s in meteors.SHOWERS
    ] == [
        ("QUA", (12, 28), (1, 12), 283.15, 230, 49, 41, 2.1, 80),
        ("LYR", (4, 14), (4, 30), 32.32, 271, 34, 49, 2.1, 18),
        ("ETA", (4, 19), (5, 28), 45.5, 338, -1, 66, 2.4, 50),
        ("SDA", (7, 12), (8, 23), 128, 340, -16, 41, 2.5, 25),
        ("PER", (7, 17), (8, 24), 140.0, 48, 58, 59, 2.2, 100),
        ("ORI", (10, 2), (11, 7), 208, 95, 16, 66, 2.5, 20),
        ("STA", (9, 20), (11, 20), 223, 52, 15, 27, 2.3, 7),
        ("NTA", (10, 20), (12, 10), 230, 58, 22, 29, 2.3, 5),
        ("LEO", (11, 6), (11, 30), 235.27, 152, 22, 71, 2.5, 15),
        ("GEM", (12, 4), (12, 20), 262.2, 112, 33, 35, 2.6, 150),
        ("URS", (12, 17), (12, 26), 270.7, 217, 76, 33, 2.8, 10),
    ]
    # The calendar gives these maxima as a whole degree and a date, with no hour.
    to_the_day = {s.code for s in meteors.SHOWERS if not s.peak_to_hour}
    assert to_the_day == {"SDA", "ORI", "STA", "NTA"}
    for shower in meteors.SHOWERS:
        assert sum(share for share, _, _ in shower.profile) == pytest.approx(1.0)


# ── When: the peak is a solar longitude, not a date ───────────────────────────


class TestPeakTime:
    @pytest.mark.parametrize(
        ("code", "published"),
        [
            # IMO 2026 Meteor Shower Calendar: the time it gives for each longitude.
            ("LYR", dt.datetime(2026, 4, 22, 19, 40, tzinfo=UTC)),
            ("LEO", dt.datetime(2026, 11, 17, 23, 45, tzinfo=UTC)),
            ("GEM", dt.datetime(2026, 12, 14, 14, 0, tzinfo=UTC)),
            ("URS", dt.datetime(2026, 12, 22, 22, 0, tzinfo=UTC)),
        ],
    )
    def test_matches_the_imo_calendar_for_2026(self, code, published):
        computed = meteors.peak_time(SHOWER[code], 2026)
        assert abs(computed - published) < dt.timedelta(minutes=30)

    def test_the_date_moves_from_year_to_year(self):
        """The Quadrantids peak on 3 January 2026 and on 4 January 2027 (UTC)."""
        a, b = (meteors.peak_time(SHOWER["QUA"], y) for y in (2026, 2027))
        assert (a.month, a.day, b.month, b.day) == (1, 3, 1, 4)
        assert 365.2 < (b - a) / dt.timedelta(days=1) < 365.3

    def test_every_peak_is_in_the_year_asked_for(self):
        for shower in meteors.SHOWERS:
            peak = meteors.peak_time(shower, 2031)
            assert peak.year == 2031, shower.code
            assert (
                abs(meteors._lon_diff(meteors.solar_longitude(peak), shower.peak_lon))
                < 1e-3
            )

    def test_a_shower_that_spans_new_year(self):
        """The Quadrantids are active from 28 December to 12 January."""
        qua = SHOWER["QUA"]
        before = meteors.occurrence(qua, dt.datetime(2026, 12, 20, tzinfo=UTC))
        during = meteors.occurrence(qua, dt.datetime(2026, 12, 29, tzinfo=UTC))
        january = meteors.occurrence(qua, dt.datetime(2027, 1, 12, 23, tzinfo=UTC))
        assert before == during == january
        start, peak, end = during
        assert start == dt.datetime(2026, 12, 28, tzinfo=UTC)
        assert (peak.year, peak.month) == (2027, 1) and start < peak < end
        assert end == dt.datetime(2027, 1, 13, tzinfo=UTC)  # through 12 January
        after = meteors.occurrence(qua, dt.datetime(2027, 1, 13, 1, tzinfo=UTC))
        assert after[0] == dt.datetime(2027, 12, 28, tzinfo=UTC)

    def test_active_flag_across_new_year(self):
        assert not of(report(SLC, dt.datetime(2026, 12, 20, tzinfo=UTC)), "QUA").active
        rep = of(report(SLC, dt.datetime(2027, 1, 2, tzinfo=UTC)), "QUA")
        assert rep.active and (rep.start, rep.end) == (
            dt.date(2026, 12, 28),
            dt.date(2027, 1, 12),
        )


# ── How many: ZHR and what takes away from it ─────────────────────────────────


class TestRate:
    def test_the_ideal_case_gives_the_zhr(self):
        """ZHR is the rate with the radiant overhead under a clear sky of magnitude 6.5 (IMO)."""
        for shower in meteors.SHOWERS:
            peak = meteors.peak_time(shower, 2026)
            seen = meteors.look(shower, *overhead(shower, peak), dark_sky(peak))
            assert seen.rate == pytest.approx(shower.zhr, rel=0.01), shower.code

    def test_one_magnitude_brighter_sky_divides_by_r(self):
        per = SHOWER["PER"]
        peak = meteors.peak_time(per, 2026)
        place = overhead(per, peak)
        seen = meteors.look(per, *place, dark_sky(peak, lm=5.5))
        assert seen.rate == pytest.approx(per.zhr / per.r, rel=0.01)
        assert seen.limit == "lp"

    def test_radiant_height_scales_by_its_sine(self):
        per = SHOWER["PER"]
        peak = meteors.peak_time(per, 2026)
        lat, lon = overhead(per, peak)
        seen = meteors.look(per, lat - 60.0, lon, dark_sky(peak))  # radiant 30° up
        assert seen.radiant_alt == pytest.approx(30.0, abs=1.0)
        assert seen.rate == pytest.approx(per.zhr * 0.5, rel=0.03)

    def test_no_meteors_from_a_radiant_below_the_horizon(self):
        per = SHOWER["PER"]
        peak = meteors.peak_time(per, 2026)
        lat, lon = overhead(per, peak)
        seen = meteors.look(per, lat, lon + 180.0, dark_sky(peak))
        assert seen.radiant_alt < 0 or seen.rate < per.zhr * 0.5
        under = meteors.look(per, -60.0, lon, dark_sky(peak))
        assert under.radiant_alt < 0 and under.rate == 0 and under.limit == "radiant"

    def test_cloud_takes_its_share(self):
        gem = SHOWER["GEM"]
        peak = meteors.peak_time(gem, 2026)
        place = overhead(gem, peak)
        half = meteors.look(gem, *place, dark_sky(peak, cloud=50.0))
        assert half.rate == pytest.approx(gem.zhr / 2, rel=0.01) and half.cloud == 50

    def test_activity_falls_away_from_the_peak(self):
        gem = SHOWER["GEM"]
        assert meteors.zhr_at(gem, gem.peak_lon) == pytest.approx(gem.zhr)
        before, after = (meteors.zhr_at(gem, gem.peak_lon + d) for d in (-1.0, 1.0))
        assert after < before < gem.zhr / 2  # the Geminids stop faster than they start
        # The Quadrantids' peak is hours wide, the Taurids' weeks.
        qua, sta = SHOWER["QUA"], SHOWER["STA"]
        assert meteors.zhr_at(qua, qua.peak_lon + 0.5) < qua.zhr / 5
        assert meteors.zhr_at(sta, sta.peak_lon + 5.0) > sta.zhr / 2

    def test_radiant_position_of_a_pole_star(self):
        pole = meteors.Shower("X", "x", (1, 1), (1, 2), 0, 0, 90, 1, 2, 1, "", ())
        when = dt.datetime(2026, 5, 1, 3, tzinfo=UTC)
        alt, az = meteors.radiant_position(pole, 40.0, -100.0, when)
        assert alt == pytest.approx(40.0) and min(az, 360 - az) < 1e-6
        # On the equator of the sky, a radiant on the meridian stands due south
        # at 90° less the latitude.
        equator = meteors.Shower("X", "x", (1, 1), (1, 2), 0, 0, 0, 1, 2, 1, "", ())
        lon = max(
            range(-180, 180),
            key=lambda x: meteors.radiant_position(equator, 40.0, x, when)[0],
        )
        alt, az = meteors.radiant_position(equator, 40.0, lon, when)
        assert alt == pytest.approx(50.0, abs=0.1) and az == pytest.approx(180, abs=2)


class TestSky:
    def test_a_natural_sky_reaches_the_magnitude_zhr_is_defined_for(self):
        assert meteors.limiting_magnitudes(1.0, -90, -90, 180) == (6.5, 6.5, 6.5)

    def test_light_pollution_only_takes_away(self):
        lms = [meteors.limiting_magnitudes(b, -90, -90, 180)[0] for b in range(1, 10)]
        assert lms == sorted(lms, reverse=True) and lms[-1] < 5.5
        # Crumey's table for a typical observer (F = 2): 5.0 at 18.5 mag/arcsec²
        # and 6.0 at 21.5.  Here F is 1.56, so 0.27 magnitudes more.
        assert meteors._limiting_magnitude(meteors._nanolamberts(18.5)) == (
            pytest.approx(5.0 + 0.27, abs=0.06)
        )
        assert meteors._limiting_magnitude(meteors._nanolamberts(21.5)) == (
            pytest.approx(6.0 + 0.27, abs=0.06)
        )

    def test_moonlight(self):
        dark, full, _ = meteors.limiting_magnitudes(1.0, -90, 60, 0)
        assert (
            dark == 6.5 and 4.5 < full < 5.5
        )  # a high full moon costs over a magnitude
        quarter = meteors.limiting_magnitudes(1.0, -90, 60, 90)[1]
        assert full < quarter < dark
        # A moon below the horizon, or a new one, costs nothing.
        assert meteors.limiting_magnitudes(1.0, -90, -5, 0)[1] == 6.5
        assert meteors.limiting_magnitudes(1.0, -90, 60, 180)[1] > 6.45
        # Under a city sky the same moon matters less.
        city = meteors.limiting_magnitudes(8.0, -90, 60, 0)
        assert city[0] - city[1] < dark - full

    def test_moonlight_matches_krisciunas_and_schaefer(self):
        """
        Their model in nanolamberts, worked by hand for a full moon 60° up.

        f(30°) = 10^5.36 · 1.81 + 10^5.4 = 665,840; I* = 10^(-0.4 · 3.84);
        X(30°) = 1.147; k = 0.2: B = 2640 nL.
        """
        assert meteors._moonlight(60.0, 0.0) == pytest.approx(2640, rel=0.01)

    def test_twilight(self):
        night = meteors.limiting_magnitudes(1.0, -18, -90, 180)[2]
        nautical = meteors.limiting_magnitudes(1.0, -12, -90, 180)[2]
        civil = meteors.limiting_magnitudes(1.0, -6, -90, 180)[2]
        assert night == 6.5 and civil < nautical < night
        # Patat et al. (2006): the zenith is at 19.7 mag/arcsec² with the sun 12° down.
        assert meteors._twilight_sqm(-12.0) == pytest.approx(19.67, abs=0.01)
        assert meteors._twilight(-16.0) == 0.0 and meteors._twilight(-15.9) > 0.0


# ── A place ───────────────────────────────────────────────────────────────────


class TestReport:
    def test_perseids_from_utah_at_new_moon(self):
        """12 August 2026: new moon, peak at 02 UT on the 13th. A dark site sees most of the ZHR."""
        rep = report(SLC, dt.datetime(2026, 8, 12, 18, tzinfo=UTC))
        per = of(rep, "PER")
        assert rep.main == "PER" and per.active and per.peak_reason is None
        assert 0.8 < rep.main_share < 1.0  # the Delta Aquariids add a few
        best = per.peak_night
        assert 55 < best.rate < 100 and not best.moon_up and best.cloud is None
        assert 9 <= best.time.hour <= 12  # the hours before dawn, radiant high
        assert 45 < best.radiant_alt < 75 and best.radiant_az < 90  # north-east
        # The night's hours rise with the radiant, and the main shower's best is among them.
        dark = [h for h in rep.hours if h.sun_alt <= meteors.DARK_SUN_ALT]
        assert max(dark, key=lambda h: h.rate).time == per.tonight.time
        assert dark[0].rate < dark[-2].rate
        assert all(h.rate == 0 for h in rep.hours if h.sun_alt > meteors.DARK_SUN_ALT)
        # In town the same night gives well under half.
        town = of(report(SLC, dt.datetime(2026, 8, 12, 18, tzinfo=UTC), 8.0), "PER")
        assert town.peak_night.rate < 0.5 * best.rate
        assert town.peak_night.limit == "lp"

    def test_full_moon_at_the_quadrantids_of_2026(self):
        """The IMO calendar: the 2026 peak is at full moon, lighting the sky all night."""
        rep = report((50.0, 10.0), dt.datetime(2026, 1, 2, 12, tzinfo=UTC))
        best = of(rep, "QUA").peak_night
        assert best.moon > 95 and best.moon_up and best.factors["moon"] < 0.6

    def test_showers_come_in_the_order_of_their_peaks(self):
        rep = report(SLC, dt.datetime(2026, 8, 12, 18, tzinfo=UTC))
        assert [s.code for s in rep.showers][:3] == ["SDA", "PER", "ORI"]
        assert of(rep, "SDA").peak_reason == "past" and of(rep, "SDA").active
        assert len(rep.showers) == len(meteors.SHOWERS)

    def test_radiant_that_never_rises(self):
        """The Perseids (declination +58°) from 45° south."""
        rep = report((-45.0, 170.0), dt.datetime(2026, 8, 12, 3, tzinfo=UTC))
        per = of(rep, "PER")
        assert per.peak_reason == "radiant"
        assert per.peak_night is None and per.tonight is None
        assert rep.main != "PER"

    def test_no_darkness_in_polar_summer(self):
        """Tromso in early August: the sun sets, but never gets 6° down."""
        now = dt.datetime(2026, 8, 12, 12, tzinfo=UTC)
        rep = report((69.7, 18.9), now)
        per = of(rep, "PER")
        assert per.active and per.peak_reason == "daylight" and per.peak_night is None
        assert rep.hours and all(h.rate == 0 for h in rep.hours) and rep.main is None
        # Midsummer: no night at all.
        assert (
            report((69.7, 18.9), dt.datetime(2026, 6, 21, 12, tzinfo=UTC)).hours == []
        )

    def test_a_dark_peak_night_that_is_over_is_past(self):
        """The day after the peak night no dark hour is left around the peak, but there was one."""
        per = of(report(SLC, dt.datetime(2026, 8, 13, 18, tzinfo=UTC)), "PER")
        assert per.active and per.peak_reason == "past" and per.peak_night is None

    def test_southern_hemisphere(self):
        now = dt.datetime(2026, 12, 13, 3, tzinfo=UTC)
        south, north = (of(report(p, now), "GEM") for p in (SYDNEY, (33.9, 151.2)))
        # The Geminids' radiant stays low in the north of Sydney's sky.
        assert 15 < south.peak_night.radiant_alt < 23.2  # 90° - (33.9° + 33°)
        assert 0 < south.peak_night.rate < 0.5 * north.peak_night.rate
        assert south.peak_night.limit == "radiant"
        assert south.peak_night.radiant_az < 60 or south.peak_night.radiant_az > 300
        # The Eta Aquariids favour the south.
        may = dt.datetime(2026, 5, 1, tzinfo=UTC)
        assert (
            of(report(SYDNEY, may), "ETA").peak_night.rate
            > 2 * of(report((52.0, 0.0), may), "ETA").peak_night.rate
        )

    def test_cloud_is_used_where_there_is_a_forecast(self):
        now = dt.datetime(2026, 8, 12, 18, tzinfo=UTC)
        clear = report(SLC, now)
        ends = now + dt.timedelta(hours=24)
        cloudy = report(SLC, now, cloud=lambda t: 80.0 if t < ends else None)
        assert cloudy.hours[3].cloud == 80
        assert cloudy.hours[3].rate == pytest.approx(0.2 * clear.hours[3].rate, abs=0.1)
        assert of(cloudy, "PER").tonight.limit == "cloud"
        # Past the forecast the rate is the clear-sky one, and says so.
        later = of(cloudy, "ORI").peak_night
        assert later.cloud is None and later.rate == of(clear, "ORI").peak_night.rate

    def test_a_night_past_the_forecast_does_not_count_as_clear(self):
        """The best hour stays on the peak night when only that night's 70% cloud is known."""
        now = dt.datetime(2026, 12, 13, 18, tzinfo=UTC)
        clear = of(report(SLC, now), "GEM").peak_night
        ends = dt.datetime(2026, 12, 14, 18, tzinfo=UTC)
        assert clear.time < ends
        seen = of(
            report(SLC, now, cloud=lambda t: 70.0 if t < ends else None), "GEM"
        ).peak_night
        assert (seen.time, seen.cloud) == (clear.time, 70)
        # An hour known to be clear wins over the unknown night too.
        gap = clear.time - dt.timedelta(hours=2)
        seen = of(
            report(
                SLC,
                now,
                cloud=lambda t: None if t >= ends else 0.0 if t == gap else 100.0,
            ),
            "GEM",
        ).peak_night
        assert (seen.time, seen.cloud) == (gap, 0)

    def test_the_moons_phase_counts_not_only_its_height(self):
        """The first quarter moon of 19 October 2026 costs less than the full one of the 26th."""
        quarter, full = (
            max(
                report(SLC, dt.datetime(2026, 10, day, 20, tzinfo=UTC)).hours,
                key=lambda h: h.moon_alt if h.sun_alt < -16 else -90.0,
            )
            for day in (18, 25)
        )
        assert 40 < quarter.moon < 70 and full.moon > 95
        assert quarter.moon_alt > 15 and full.moon_alt > 15
        assert full.limiting_magnitude < 5.7 < quarter.limiting_magnitude < 6.4

    def test_twilight_lowers_the_first_dark_hours(self):
        """Edinburgh in August: the first dark hour has the sun 8° down, midnight 19°."""
        rep = report((56.0, -3.2), dt.datetime(2026, 8, 12, 12, tzinfo=UTC))
        dusk = next(h for h in rep.hours if h.sun_alt <= meteors.DARK_SUN_ALT)
        deep = min(rep.hours, key=lambda h: h.sun_alt)
        assert dusk.sun_alt > -12 and dusk.moon_alt < 0
        assert dusk.limiting_magnitude < deep.limiting_magnitude - 0.5
        assert 0 < dusk.rate < deep.rate

    def test_showers_out_of_season_add_nothing(self):
        """No shower is active in the middle of March."""
        rep = report(SLC, dt.datetime(2026, 3, 15, 18, tzinfo=UTC))
        assert not any(s.active or s.tonight for s in rep.showers)
        assert rep.hours and all(h.rate == 0 for h in rep.hours)
        assert rep.main is None and rep.main_share == 0
        assert all(h.radiant_alt is None for h in rep.hours)

    def test_the_peak_nights_best_hour_is_still_to_come(self):
        """Once the best hour has passed, the next best one is named."""
        first = of(report(SLC, dt.datetime(2026, 8, 12, 18, tzinfo=UTC)), "PER")
        now = first.peak_night.time + dt.timedelta(hours=1, minutes=20)
        later = of(report(SLC, now), "PER").peak_night
        assert later.time >= now.replace(minute=0)
        assert later.rate <= first.peak_night.rate

    def test_the_main_shower_is_the_strongest_of_the_best_hour(self):
        """14 November: the Leonids and both Taurids, none of them half of it."""
        rep = report(SLC, dt.datetime(2026, 11, 14, 20, tzinfo=UTC))
        best = max(rep.hours, key=lambda h: h.rate)
        assert rep.main in {"NTA", "LEO"} and 0.33 < rep.main_share <= 0.5
        main = of(rep, rep.main).tonight.rate
        assert rep.main_share * best.rate <= main + 0.1


# ── The endpoint and the page ─────────────────────────────────────────────────


@pytest.fixture
def forecast(monkeypatch):
    """Open-Meteo's cloud forecast: 40% low cloud for three days from yesterday."""
    calls = []
    day = dt.datetime.now(UTC).replace(hour=0, minute=0) - dt.timedelta(days=1)
    times = [
        (day + dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(96)
    ]

    async def fake(client, lat, lon):
        calls.append((lat, lon))
        return [{"hourly": hourly(times, low=40)}] * 2

    monkeypatch.setattr(public_api.weather, "fetch_forecast", fake)
    return calls


def hourly(times, low=0, mid=0, high=0):
    """Open-Meteo's cloud series with the same cover in every hour."""
    n = len(times)
    return {
        "time": times,
        "cloud_cover": [max(low, mid, high)] * n,
        "cloud_cover_low": [low] * n,
        "cloud_cover_mid": [mid] * n,
        "cloud_cover_high": [high] * n,
    }


class TestEndpoint:
    @pytest.fixture(autouse=True)
    def class_4_sky(self, monkeypatch):
        """The same sky glow whether or not the raster is installed."""
        monkeypatch.setattr(
            light_pollution, "_grid", np.full((1800, 3600), 4.0, dtype=np.float32)
        )

    def test_rounds_caches_and_types(self, web, forecast):
        r = web.get("/api/public/meteors?lat=40.76&lon=-111.89")
        assert r.status_code == 200 and "max-age" in r.headers["cache-control"]
        d = r.json()
        assert (d["lat"], d["lon"]) == (40.8, -111.9)
        assert d["timezone"] == "America/Denver" and d["cloud_forecast"] is True
        assert d["bortle"] == 4.0 and d["limiting_magnitude"] == 6.2
        peaks = [s["peak"] for s in d["showers"]]
        assert peaks == sorted(peaks) and len(peaks) == 11
        assert all(h["cloud"] == 40 for h in d["hours"])
        looks = [s["peak_night"] for s in d["showers"] if s["peak_night"]]
        assert looks and set(looks[0]["factors"]) == {
            "activity",
            "radiant",
            "lp",
            "moon",
            "twilight",
            "cloud",
        }
        web.get("/api/public/meteors?lat=40.8&lon=-111.9")  # the same 0.1° cell
        assert forecast == [(40.8, -111.9)]

    def test_works_without_a_cloud_forecast(self, web, monkeypatch):
        async def boom(client, lat, lon):
            raise RuntimeError("secret upstream detail")

        monkeypatch.setattr(public_api.weather, "fetch_forecast", boom)
        r = web.get("/api/public/meteors?lat=40.8&lon=-111.9")
        assert r.status_code == 200 and "secret" not in r.text
        d = r.json()
        assert d["cloud_forecast"] is False and len(d["showers"]) == 11
        assert all(h["cloud"] is None for h in d["hours"])

    def test_an_answer_without_a_forecast_is_kept_a_minute(
        self, web, forecast, monkeypatch
    ):
        later, real = [0.0], time.monotonic
        monkeypatch.setattr(time, "monotonic", lambda: real() + later[0])
        with monkeypatch.context() as down:
            down.setattr(public_api, "_allowance_wait", lambda: 60)
            for _ in range(2):  # computed, then from the cache
                r = web.get("/api/public/meteors?lat=40.8&lon=-111.9")
                assert r.json()["cloud_forecast"] is False
                assert "max-age=60" in r.headers["cache-control"]
        later[0] += 61
        r = web.get("/api/public/meteors?lat=40.8&lon=-111.9")
        assert r.json()["cloud_forecast"] is True and len(forecast) == 1
        assert "max-age=600" in r.headers["cache-control"]
        later[0] += 1700  # one with a forecast stays for half an hour
        web.get("/api/public/meteors?lat=40.8&lon=-111.9")
        assert len(forecast) == 1

    def test_cirrus_only_dims(self):
        when = ["2026-08-12T03:00"]
        cover = lambda **layers: public_api._cloud_by_hour(hourly(when, **layers))  # noqa: E731
        assert cover(low=100)[when[0]] == pytest.approx(100, abs=1)
        assert cover(high=100)[when[0]] == pytest.approx(33, abs=1)
        # An hour the forecast has no value for is unknown, not clear.
        assert public_api._cloud_by_hour(hourly(when) | {"cloud_cover": [None]}) == {}

    def test_spares_the_weather_allowance(self, web, forecast, monkeypatch):
        monkeypatch.setattr(public_api, "_allowance_wait", lambda: 60)
        d = web.get("/api/public/meteors?lat=40.8&lon=-111.9").json()
        assert d["cloud_forecast"] is False and forecast == []

    def test_has_a_budget_of_its_own(self, web, forecast, monkeypatch):
        monkeypatch.setattr(
            public_api, "_meteors_budget", common.Budget(per_minute=1, per_day=10)
        )
        assert web.get("/api/public/meteors?lat=40.8&lon=-111.9").status_code == 200
        assert web.get("/api/public/meteors?lat=40.8&lon=-111.9").status_code == 200
        r = web.get("/api/public/meteors?lat=50&lon=10")
        assert r.status_code == 429 and "retry-after" in r.headers
        assert not public_api._point_budget._calls  # the aurora map's checks go on

    @pytest.mark.parametrize(
        "query", ["lat=91&lon=0", "lat=0&lon=181", "lat=x&lon=0", ""]
    )
    def test_bad_coordinates_are_422(self, web, query):
        assert web.get(f"/api/public/meteors?{query}").status_code == 422


class TestPage:
    def test_is_served_like_the_dashboard(self, web):
        r = web.get("/meteors")
        assert r.status_code == 200
        assert r.headers["content-security-policy"] == common.CONTENT_SECURITY_POLICY
        assert r.text.index("/static/nav.js") < r.text.index("/static/meteors.js")
        js = web.get("/static/meteors.js").text
        assert '"/api/public/meteors?lat="' in js and "innerHTML" not in js
        assert (
            r.text.count("/static/logo_meteors.svg") == 2
        )  # the corner and the tab's icon
        assert web.get("/static/logo_meteors.svg").status_code == 200
        # A member's own place stays out of the address bar.
        assert (
            "if (!home) {\n      history.replaceState" in js
            and "mine.address, true)" in js
        )

    def test_names_every_source_it_uses(self, web):
        page = web.get("/meteors").text
        for source in (
            "International Meteor Organization",
            "Jenniskens",
            "Krisciunas",
            "Patat",
            "Crumey",
            "Open-Meteo",
            "Photon",
        ):
            assert source in page

    def test_every_factor_and_reason_has_words(self, web):
        """A factor or a reason the server can send is one the page can say."""
        js = web.get("/static/meteors.js").text
        when = dt.datetime(2026, 8, 13, 9, tzinfo=UTC)
        look = meteors.look(SHOWER["PER"], *SLC, dark_sky(when))
        for name in look.factors:
            assert re.search(rf'\[?"?{name}"?[,:\]]', js), name
        for reason in ("radiant", "daylight", "past"):
            assert f'peak_reason === "{reason}"' in js
