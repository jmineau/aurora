"""
The sky chart: positions against published ones, the faintest star, the endpoint.

The published values are from JPL Horizons (https://ssd.jpl.nasa.gov/horizons/),
read on 2026-12-29: geocentric astrometric positions (ICRF), apparent positions
of date, visual magnitudes, and for two sites the airless apparent azimuth and
elevation and the local apparent sidereal time.
"""

import datetime as dt
import json
import shutil
import subprocess
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from astral.sidereal import lmst

from opennight.public import common, sky

UTC = dt.UTC
TIMES = (
    dt.datetime(1990, 3, 1, 6, tzinfo=UTC),
    dt.datetime(2010, 6, 15, 0, tzinfo=UTC),
    dt.datetime(2026, 12, 29, 3, tzinfo=UTC),
    dt.datetime(2045, 9, 10, 12, tzinfo=UTC),
)
# Per planet and time: RA and Dec (ICRF), RA and Dec (apparent, of date), V magnitude.
PLANETS = {
    "Mercury": (
        (328.99986, -14.82947, 328.86472, -14.87806, -0.545),
        (66.78477, 20.62702, 66.93792, 20.65017, -0.899),
        (275.44258, -24.85698, 275.85463, -24.84420, -1.183),
        (170.56584, 5.77332, 171.15316, 5.52355, -1.704),
    ),
    "Venus": (
        (299.54910, -15.53482, 299.40928, -15.56397, -4.814),
        (123.26345, 21.97834, 123.41724, 21.94680, -3.982),
        (228.75548, -14.57561, 229.12948, -14.67572, -4.596),
        (207.83547, -12.52091, 208.44630, -12.74589, -4.118),
    ),
    "Mars": (
        (294.38844, -22.32015, 294.24179, -22.34449, 1.308),
        (156.27368, 11.14062, 156.41490, 11.08659, 1.181),
        (161.91911, 11.09264, 162.27952, 10.94783, -0.070),
        (133.81853, 18.53124, 134.46393, 18.35597, 1.654),
    ),
    "Jupiter": (
        (91.06062, 23.45667, 90.91691, 23.45953, -2.385),
        (1.34906, -0.73309, 1.48646, -0.67327, -2.340),
        (148.78112, 13.63991, 149.15255, 13.50978, -2.390),
        (337.56165, -10.86313, 338.17383, -10.62518, -2.879),
    ),
    "Saturn": (
        (294.02154, -21.37098, 293.87581, -21.39508, 0.608),
        (178.99861, 3.02292, 179.13733, 2.96295, 0.911),
        (8.18387, 0.84577, 8.53291, 0.99568, 0.723),
        (243.76057, -19.56995, 244.42921, -19.68318, 0.480),
    ),
}
# Apparent RA and Dec of date at the same times.
MOON = (
    (28.57829, 17.14385),
    (119.42599, 19.23277),
    (166.98465, 3.17171),
    (161.20239, 6.23427),
)
SUN = (
    (341.89953, -7.67244),
    (83.26340, 23.29380),
    (278.04672, -23.23149),
    (169.14378, 4.66737),
)
# Two sites, one in each hemisphere: (lat, lon), the local apparent sidereal
# time in hours, and (azimuth, elevation) of the moon, Jupiter and the sun.
SITES = {
    (40.8, -111.9): (
        (9.1258208437, 10.0848922135, 2.0460368479, 3.8687567228),
        {
            "moon": (
                (294.808498, -2.979778),
                (241.132494, 54.750456),
                (53.335464, -31.508514),
                (76.618152, -6.778243),
            ),
            "jupiter": (
                (260.088437, 47.967808),
                (317.840785, -41.437513),
                (60.703365, -11.428520),
                (255.363616, 0.603229),
            ),
            "sun": (
                (319.219196, -50.095678),
                (275.007529, 31.245832),
                (265.454463, -31.707647),
                (72.330936, -12.628898),
            ),
        },
    ),
    (-33.9, 151.2): (
        (2.6658252444, 3.6249001643, 19.5860433778, 21.4087653106),
        {
            "moon": (
                (346.156430, 37.016380),
                (59.939137, 7.454526),
                (250.203150, -32.646783),
                (218.382616, -57.222938),
            ),
            "jupiter": (
                (47.487110, 14.942370),
                (292.283184, 30.486348),
                (246.185372, -52.041448),
                (37.821508, 61.981412),
            ),
            "sun": (
                (282.167041, 30.614871),
                (29.738748, 26.544314),
                (303.638195, 72.572591),
                (227.881880, -50.872643),
            ),
        },
    ),
}


def _apart(alt1, az1, alt2, az2):
    """Angle between two directions given as altitude and azimuth."""
    return sky.separation(az1, alt1, az2, alt2)


class TestPositions:
    @pytest.mark.parametrize("name", sky.PLANETS)
    def test_planets_are_within_a_seventh_of_a_degree(self, name):
        for when, (ra, dec, *_) in zip(TIMES, PLANETS[name], strict=True):
            got = sky.planet(name, when)
            assert sky.separation(got[0], got[1], ra, dec) < 0.15, when

    @pytest.mark.parametrize("name", sky.PLANETS)
    def test_planet_magnitudes(self, name):
        # Saturn's rings are left out: it reads up to 0.7 too faint when they are open.
        tolerance = 0.7 if name == "Saturn" else 0.1
        for when, row in zip(TIMES, PLANETS[name], strict=True):
            assert sky.planet(name, when)[2] == pytest.approx(row[4], abs=tolerance)

    def test_venus_near_inferior_conjunction(self):
        """The second branch of its formula: a thin crescent, phase angle 171°."""
        mag = sky.planet("Venus", dt.datetime(2026, 10, 25, tzinfo=UTC))[2]
        assert mag == pytest.approx(-4.192, abs=0.05)

    def test_moon_and_sun(self):
        for when, moon, sun in zip(TIMES, MOON, SUN, strict=True):
            ra, dec, distance = sky.moon(when)
            assert sky.separation(ra, dec, *moon) < 0.03
            assert 55.0 < distance < 64.0  # Earth radii
            assert sky.separation(*sky.sun(when), *sun) < 0.01

    def test_precession_takes_j2000_to_the_date(self):
        """Horizons' apparent place is its ICRF place precessed (plus nutation and aberration, under 0.02°)."""
        for name, rows in PLANETS.items():
            for when, (ra, dec, ra_date, dec_date, _) in zip(TIMES, rows, strict=True):
                got = sky.of_date(ra, dec, sky.precession(when))
                assert sky.separation(*got, ra_date, dec_date) < 0.02, (name, when)
        # 45 years move a star on the ecliptic by 0.63°.
        assert sky.separation(
            *sky.of_date(0.0, 0.0, sky.precession(TIMES[3])), 0.0, 0.0
        ) == pytest.approx(0.638, abs=0.01)

    def test_sidereal_time(self):
        for (_, lon), (hours, _) in SITES.items():
            for when, last in zip(TIMES, hours, strict=True):
                off = (lmst(when, lon) - last * 15.0 + 180.0) % 360.0 - 180.0
                assert abs(off) < 0.01  # mean against apparent: nutation only

    @pytest.mark.parametrize("site", SITES)
    def test_altitude_and_azimuth_in_both_hemispheres(self, site):
        for i, when in enumerate(TIMES):
            s = sky.step(*site, when, 4.0, sky.ephemeris(when))
            published = SITES[site][1]
            for name, alt, az in (
                ("moon", s.alt[0], s.az[0]),  # with its parallax, up to a degree
                ("jupiter", s.alt[4], s.az[4]),
                ("sun", s.sun_alt, s.sun_az),
            ):
                want_az, want_alt = published[name][i]
                assert _apart(alt, az, want_alt, want_az) < 0.15, (name, when)


class TestStars:
    """The one formula the page repeats for the stars (sky_math.js)."""

    def test_the_pole_star_is_as_high_as_the_latitude(self):
        for lat in (-90.0, -33.9, 0.0, 40.8, 90.0):
            for lst in (0.0, 123.0, 359.0):
                assert sky.altaz(10.0, 90.0, lat, lst)[0] == pytest.approx(lat)

    def test_a_star_crosses_the_meridian_when_the_sidereal_time_is_its_right_ascension(
        self,
    ):
        # Sirius from Salt Lake City: due south, 90 - (40.8 + 16.7) up.
        alt, az = sky.altaz(101.29, -16.72, 40.8, 101.29)
        assert (alt, az) == pytest.approx((32.48, 180.0))
        # From Sydney it passes north of overhead.
        alt, az = sky.altaz(101.29, -16.72, -33.9, 101.29)
        assert alt == pytest.approx(72.82) and az % 360.0 == pytest.approx(
            0.0, abs=1e-6
        )

    def test_a_star_on_the_equator_rises_due_east_six_hours_before(self):
        for lat in (-60.0, 0.0, 45.0):
            alt, az = sky.altaz(50.0, 0.0, lat, 50.0 - 90.0)
            assert alt == pytest.approx(0.0, abs=1e-9) and az == pytest.approx(90.0)

    def test_at_the_poles_a_star_keeps_its_height(self):
        for lst in (0.0, 90.0, 200.0):
            assert sky.altaz(30.0, 25.0, 90.0, lst)[0] == pytest.approx(25.0)
            assert sky.altaz(30.0, 25.0, -90.0, lst)[0] == pytest.approx(-25.0)

    def test_the_star_table(self):
        table = json.loads((common.STATIC_DIR / "sky_stars.json").read_text())
        stars = table["stars"]
        assert stars[0] == [101.29, -16.72, -1.46, "Sirius"]
        assert all(
            0.0 <= ra < 360.0 and -90.0 <= dec <= 90.0 and -1.5 <= mag < 4.6
            for ra, dec, mag, _ in stars
        )
        assert [s[2] for s in stars] == sorted(s[2] for s in stars)
        # Every star to magnitude 3 is there: the catalogue has 184, some of them close pairs.
        assert sum(mag <= 3.0 for _, _, mag, _ in stars) > 165
        # The rest to magnitude 6.5, in tenths, brightest first and none of them twice.
        faint = list(zip(*[iter(table["faint"])] * 3, strict=True))
        assert 8000 < len(faint) + len(stars) <= 8577
        assert all(0 <= ra <= 3600 and -900 <= dec <= 900 for ra, dec, _ in faint)
        assert [m for _, _, m in faint] == sorted(m for _, _, m in faint)
        assert faint[0][2] >= 30 and faint[-1][2] == 65
        assert not {
            (round(10 * r), round(10 * d)) for r, d, m, _ in stars if m <= 3
        } & {(r, d) for r, d, _ in faint}
        names = [name for name, _ in table["figures"]]
        assert (
            "Cassiopeia" in names and "Crux" in names and len(set(names)) == len(names)
        )
        for _, lines in table["figures"]:
            assert all(
                0 <= a < len(stars) and 0 <= b < len(stars) and a != b for a, b in lines
            )
        # Cassiopeia's W, the star chart's icon: five stars in a row.
        cas = dict(table["figures"])["Cassiopeia"]
        assert [stars[a][3] for a, _ in cas] + [stars[cas[-1][1]][3]] == [
            "Segin",
            "Ruchbah",
            "",  # Gamma Cassiopeiae has no IAU name
            "Schedar",
            "Caph",
        ]

    def test_the_page_and_the_server_place_a_star_alike(self):
        node = shutil.which("node")
        if node is None:
            pytest.skip("node is not installed")
        cases = [
            (101.29, -16.72, 40.8, 30.69),
            (279.23, 38.78, -33.9, 200.0),
            (10.0, 89.0, 90.0, 0.0),
            (213.92, 19.18, -90.0, 359.9),
        ]
        rotation = sky.precession(TIMES[3])
        script = (
            f"const m = require({json.dumps(str(common.STATIC_DIR / 'sky_math.js'))});"
            f"const cases = {json.dumps(cases)}, r = {json.dumps(rotation.tolist())};"
            "console.log(JSON.stringify(cases.map(c => "
            "[m.altaz(c[0], c[1], c[2], c[3]), m.ofDate(c[0], c[1], r)])));"
        )
        out = subprocess.run(
            [node, "-e", script], capture_output=True, text=True, check=True
        )
        for case, (altaz, of_date) in zip(cases, json.loads(out.stdout), strict=True):
            assert altaz == pytest.approx(sky.altaz(*case))
            assert of_date == pytest.approx(sky.of_date(case[0], case[1], rotation))

    def test_the_page_draws_the_right_way_round(self):
        """Check the drawing arithmetic of sky_math.js, which has no twin in Python."""
        node = shutil.which("node")
        if node is None:
            pytest.skip("node is not installed")
        down, up = {"sun_alt": -5}, {"sun_alt": 5}
        # Salt Lake City on 2026-12-26 at 21:30 local time: a waning moon low in the east.
        when = dt.datetime(2026, 12, 27, 4, 30, tzinfo=UTC)
        at = sky.step(40.8, -111.9, when, 4.0, sky.ephemeris(when))
        waning = [at.alt[0], at.az[0], at.sun_alt, at.sun_az]
        script = (
            f"const m = require({json.dumps(str(common.STATIC_DIR / 'sky_math.js'))});"
            f"const down = {json.dumps(down)}, up = {json.dumps(up)}, w = {json.dumps(waning)};"
            "console.log(JSON.stringify({"
            "xy: [[90, 0], [0, 0], [0, 90], [0, 180], [0, 270], [45, 90]].map(p => m.xy(p[0], p[1], 100)),"
            "moon: [0.25, 0.5, 0.75, 1].map(lit => m.moonPath(lit, 4)),"
            "compass: [0, 11, 12, 90, 180, 225, 348.7, 359].map(m.compass),"
            "sunward: [m.sunward(90, 0, 0, 270, 100), m.sunward(0, 180, -89, 0, 100),"
            " m.sunward(30, 180, 10, 240, 100), m.sunward(w[0], w[1], w[2], w[3], 100)],"
            "range: [m.nightRange([up, up, down, down, down, up, up]), m.nightRange([down, down, up]),"
            " m.nightRange([up, up]), m.nightRange([down, up, down, down, up]), m.nightRange([down, down])],"
            "opening: [[[1, -5, -13, -20, 1], 0], [[1, -5, -13, 1], 1], [[1, -5, -7, -4, 1], 0],"
            " [[9, 3, 5], 0], [[-13, 1], 1]].map(([alts, i]) =>"
            " m.opening(alts.map(a => ({sun_alt: a})), i, alts.length - 1))"
            "}))"
        )
        out = json.loads(
            subprocess.run(
                [node, "-e", script], capture_output=True, text=True, check=True
            ).stdout
        )
        # Overhead in the middle; north up (y grows downward), east on the left.
        expected = [(0, 0), (0, -100), (-100, 0), (0, 100), (100, 0), (-50, 0)]
        for got, want in zip(out["xy"], expected, strict=True):
            assert got == pytest.approx(want, abs=1e-9)
        # The moon's lit side: the right half of the edge, then the terminator,
        # which bulges into the dark half only when more than half is lit.
        assert out["moon"] == [
            "M0 -4A4 4 0 0 1 0 4A2.00 4 0 0 0 0 -4Z",
            "M0 -4A4 4 0 0 1 0 4A0.00 4 0 0 1 0 -4Z",
            "M0 -4A4 4 0 0 1 0 4A2.00 4 0 0 1 0 -4Z",
            "M0 -4A4 4 0 0 1 0 4A4.00 4 0 0 1 0 -4Z",
        ]
        assert out["compass"] == ["N", "N", "NNE", "E", "S", "SW", "NNW", "N"]
        toward_west, away_from_middle, between, salt_lake = out["sunward"]
        # From overhead the sun in the west is to the right.
        assert toward_west == pytest.approx(0, abs=0.01)
        # A sun under the feet is straight down from a moon on the southern
        # horizon: outward on the chart, where a straight line to the sun's
        # place on the chart would point inward.
        assert away_from_middle == pytest.approx(90, abs=0.5)
        # A sun a little lower and to the west: right and outward.
        assert 0 < between < 90
        # The waning moon is lit from the sun's side by the short way round, under
        # the northern horizon: outward and to the north, which is up and to the
        # left.  A straight line to the sun's place on the chart points right (-3°).
        assert salt_lake == pytest.approx(-138, abs=2)
        # Dark; twilight now; a northern summer night; the midnight sun; after sunrise.
        assert out["opening"] == [2, 1, 2, 1, 1]
        assert out["range"] == [[1, 5], [0, 2], None, [1, 4], [0, 1]]


class TestFaintestStar:
    def test_moonlight_matches_the_published_example(self):
        """Check specsim's example: sky 20° and moon 70° from the zenith, 50° apart, phase 0.25, k = 0.15."""
        nl = sky.moonlight(20.0, 70.0, 50.0, 45.0, extinction=0.15)
        assert sky._mag_arcsec2(nl) == pytest.approx(19.855, abs=0.001)

    def test_brightness_units_go_both_ways(self):
        assert sky._mag_arcsec2(sky._nanolamberts(21.3)) == pytest.approx(21.3)

    def test_a_moonless_sky_is_the_light_pollution_alone(self):
        assert sky.sky_brightness(1.0, -5.0, 0.0) == pytest.approx(22.0)
        assert sky.sky_brightness(4.0, -5.0, 0.0) == pytest.approx(21.3)
        assert sky.sky_brightness(9.0, -5.0, 0.0) == pytest.approx(17.5)

    def test_the_moon_brightens_a_dark_sky_more_than_a_city_sky(self):
        full_high = sky.sky_brightness(1.0, 60.0, 0.0)
        assert 17.0 < full_high < 18.5  # about four magnitudes brighter than no moon
        assert sky.sky_brightness(1.0, 60.0, 90.0) > full_high  # a half moon: less
        assert sky.sky_brightness(1.0, 10.0, 0.0) > full_high  # a low moon: less
        assert 17.5 - sky.sky_brightness(9.0, 60.0, 0.0) < 1.0

    def test_limiting_magnitude_matches_the_published_table(self):
        """https://en.wikipedia.org/wiki/Limiting_magnitude, "Limiting magnitudes with F = 2"."""
        for sky_mag, limit in ((18.5, 5.0), (19.5, 5.3), (20.5, 5.7), (21.5, 6.0)):
            assert sky.limiting_magnitude(sky_mag, -30.0) == pytest.approx(
                limit, abs=0.06
            )

    def test_twilight_only_ever_hides_stars(self):
        night = sky.limiting_magnitude(21.5, -18.0)
        limits = [sky.limiting_magnitude(21.5, alt) for alt in range(-18, 13)]
        assert limits == sorted(limits, reverse=True) and limits[0] == night
        assert sky.limiting_magnitude(21.5, -6.0) == pytest.approx(1.5)
        assert sky.limiting_magnitude(21.5, 0.0) == pytest.approx(-2.5)
        # A sky brighter than twilight's rule keeps its own limit.
        assert sky.limiting_magnitude(10.0, -17.0) == sky.limiting_magnitude(
            10.0, -40.0
        )

    def test_stars_in_reach(self):
        assert sky.stars_in_reach(-2.0) == 0
        assert sky.stars_in_reach(3.0) == 92  # half of the 184 to magnitude 3
        assert sky.stars_in_reach(6.5) == sky.stars_in_reach(8.0) == 4300
        counts = [sky.stars_in_reach(m / 2) for m in range(-2, 14)]
        assert counts == sorted(counts)


class TestNight:
    def test_the_night_starts_at_noon_by_the_sun(self):
        date = dt.date(2026, 12, 28)
        assert sky.night_start(0.0, date) == dt.datetime(2026, 12, 28, 12, tzinfo=UTC)
        assert sky.night_start(-111.9, date) == dt.datetime(
            2026, 12, 28, 19, tzinfo=UTC
        )
        assert sky.night_start(151.2, date) == dt.datetime(2026, 12, 28, 2, tzinfo=UTC)

    def test_the_date_is_the_evening_s_until_noon_next_day(self):
        # 04:00 in Salt Lake City on the 29th is still the night of the 28th.
        before_dawn = dt.datetime(2026, 12, 29, 11, tzinfo=UTC)
        assert sky.solar_date(-111.9, before_dawn) == dt.date(2026, 12, 28)
        afternoon = dt.datetime(2026, 12, 29, 21, tzinfo=UTC)
        assert sky.solar_date(-111.9, afternoon) == dt.date(2026, 12, 29)
        # Either side of the date line.
        for lon in (-180.0, 180.0):
            start = sky.night_start(lon, sky.solar_date(lon, before_dawn))
            assert start <= before_dawn < start + dt.timedelta(days=1)


@pytest.fixture
def chart(api):
    sky.reset_caches()
    yield lambda **params: api.get("/api/public/sky", params=params)
    sky.reset_caches()


class TestEndpoint:
    def test_a_night_at_a_point(self, chart):
        r = chart(lat=40.76, lon=-111.89, date="2026-12-28")
        assert r.status_code == 200
        assert r.headers["cache-control"] == "public, max-age=3600"
        d = r.json()
        assert (d["lat"], d["lon"], d["date"]) == (40.8, -111.9, "2026-12-28")
        assert d["start"] == "2026-12-28T19:00:00Z" and d["step_minutes"] == 15
        assert d["timezone"] == "America/Denver"
        assert d["bodies"] == ["Moon", "Mercury", "Venus", "Mars", "Jupiter", "Saturn"]
        steps = d["steps"]
        assert len(steps) == 97 and all(len(s["alt"]) == 6 for s in steps)
        # Noon, midnight, noon.
        assert steps[0]["sun_alt"] > 20 and steps[48]["sun_alt"] < -60
        assert steps[96]["sun_alt"] > 20
        # 03:00 UTC on the 29th is step 32: the values Horizons gives for this site.
        moon, jupiter = (
            SITES[(40.8, -111.9)][1]["moon"][2],
            SITES[(40.8, -111.9)][1]["jupiter"][2],
        )
        assert _apart(steps[32]["alt"][0], steps[32]["az"][0], moon[1], moon[0]) < 0.2
        assert (
            _apart(steps[32]["alt"][4], steps[32]["az"][4], jupiter[1], jupiter[0])
            < 0.2
        )
        assert d["magnitudes"][4] == pytest.approx(-2.4, abs=0.05)
        assert (
            0.6 < d["moon_lit"] < 0.72
        )  # Horizons: phase angle 69°, so 68 % lit, at 03:00
        assert all(s["limit"] <= s["limit_dark"] for s in steps)
        assert all(s["stars"] <= s["stars_dark"] for s in steps)
        assert steps[0]["stars"] == 0 and steps[40]["stars"] > 500
        # The geomagnetic pole is a little east of north from Utah.
        assert 0 < d["aurora_az"] < 20
        assert np.array(d["precession"]).shape == (3, 3)

    def test_without_a_date_it_is_the_night_under_way_or_coming(self, chart):
        d = chart(lat=40.8, lon=-111.9).json()
        now = dt.datetime.now(UTC)
        start = dt.datetime.fromisoformat(d["start"])
        assert start <= now < start + dt.timedelta(days=1)

    def test_no_light_pollution_map_is_said(self, chart, monkeypatch):
        monkeypatch.setattr(sky.light_pollution, "_load_grid", lambda: None)
        d = chart(lat=40.8, lon=-111.9, date="2026-12-28").json()
        assert d["bortle_mapped"] is False and d["sky"] == 21.3
        monkeypatch.setattr(
            sky.light_pollution, "_load_grid", lambda: np.full((1800, 3600), 8.0)
        )
        sky.reset_caches()  # a server reads its map once, so a chart is kept
        d = chart(lat=40.8, lon=-111.9, date="2026-12-28").json()
        assert d["bortle_mapped"] is True and d["bortle"] == 8.0 and d["sky"] == 18.0
        # A city sky shows fewer stars than a dark one in the middle of the night.
        assert d["steps"][40]["limit"] < d["steps"][40]["limit_dark"] - 0.5

    def test_the_southern_hemisphere(self, chart):
        d = chart(lat=-33.9, lon=151.2, date="2026-06-21").json()
        assert d["timezone"] == "Australia/Sydney"
        assert d["steps"][48]["sun_alt"] < -70  # midwinter midnight
        assert 150 < d["aurora_az"] < 210  # toward the southern pole

    def test_daylight_all_night_in_summer(self, chart):
        d = chart(lat=69.7, lon=19.0, date="2026-06-21").json()
        assert all(s["sun_alt"] > 0 for s in d["steps"])
        assert all(s["stars"] == 0 for s in d["steps"])
        # Under the auroral oval the aurora has no one direction.
        assert d["aurora_az"] is None
        # And dark all day in winter.
        d = chart(lat=69.7, lon=19.0, date="2026-12-21").json()
        assert all(s["sun_alt"] < 0 for s in d["steps"])

    @pytest.mark.parametrize("lat", [90, -90])
    def test_the_poles(self, chart, lat):
        d = chart(lat=lat, lon=0, date="2026-03-01").json()
        assert len(d["steps"]) == 97
        # At a pole nothing rises or sets within a day: the sun stays on its side of the horizon.
        up = [s["sun_alt"] > 0 for s in d["steps"]]
        assert all(up) or not any(up)
        assert up[0] is (lat < 0)  # 1 March: still southern summer

    def test_what_is_refused(self, chart):
        assert chart(lat=91, lon=0).status_code == 422
        assert chart(lat=0, lon=181).status_code == 422
        assert chart(lat=0, lon=0, date="tonight").status_code == 422
        r = chart(lat=0, lon=0, date="2051-01-01")
        assert r.status_code == 422 and "1800 to 2050" in r.json()["detail"]
        assert chart(lat=0, lon=0, date="1799-12-31").status_code == 422

    def test_other_nights_are_limited_by_the_minute_and_kept(self, chart, monkeypatch):
        monkeypatch.setattr(
            sky, "_night_budget", common.Budget(per_minute=2, per_day=10**9)
        )
        assert chart(lat=10, lon=0, date="2026-01-01").status_code == 200
        assert chart(lat=10, lon=0, date="2026-01-02").status_code == 200
        r = chart(lat=10, lon=0, date="2026-01-03")
        assert r.status_code == 429 and 0 < int(r.headers["retry-after"]) <= 61
        # A night that is kept costs nothing, from any place that shares its noon hour.
        assert chart(lat=-45, lon=5, date="2026-01-02").status_code == 200
        monkeypatch.setattr(sky, "_NIGHTS_MAX", 1)
        monkeypatch.setattr(
            sky, "_night_budget", common.Budget(per_minute=9, per_day=10**9)
        )
        assert chart(lat=10, lon=0, date="2026-01-04").status_code == 200
        assert len(sky._nights) == 1

    def test_a_chart_is_kept_and_new_ones_are_limited(self, chart, monkeypatch):
        monkeypatch.setattr(
            sky, "_answer_budget", common.Budget(per_minute=1, per_day=10**9)
        )
        assert chart(lat=10, lon=0).status_code == 200
        r = chart(lat=20, lon=0)
        assert r.status_code == 429 and 0 < int(r.headers["retry-after"]) <= 61
        # The one that is kept still answers, also for a place that rounds to it.
        assert chart(lat=10.04, lon=0).status_code == 200

    def test_tonight_costs_nothing_and_is_never_dropped(self, chart, monkeypatch):
        monkeypatch.setattr(
            sky, "_night_budget", common.Budget(per_minute=1, per_day=10**9)
        )
        monkeypatch.setattr(sky, "_NIGHTS_MAX", 1)
        # A stranger uses up the minute and fills the cache with an old night.
        assert chart(lat=10, lon=0, date="2026-01-01").status_code == 200
        assert chart(lat=10, lon=0, date="2026-01-02").status_code == 429
        # Tonight still answers, at every longitude and beside the date line.
        for lon in (-111.9, 0, 151.2, -171.8):
            assert chart(lat=10, lon=lon).status_code == 200
        # So does the night after it, which the page opens in the morning.
        tonight = dt.date.fromisoformat(chart(lat=10, lon=0).json()["date"])
        following = (tonight + dt.timedelta(days=1)).isoformat()
        assert chart(lat=10, lon=0, date=following).status_code == 200
        kept = len(sky._nights)
        assert kept >= 4
        # Old nights go, tonight's stay.
        monkeypatch.setattr(
            sky, "_night_budget", common.Budget(per_minute=9, per_day=10**9)
        )
        assert chart(lat=10, lon=0, date="2026-01-05").status_code == 200
        assert len(sky._nights) == kept
        assert not any(s.year == 2026 and s.month == 1 for s in sky._nights)

    @pytest.mark.parametrize(
        ("lat", "lon", "zone"),
        [
            (-13.8, -171.8, "Pacific/Apia"),  # a day ahead of the sun
            (1.9, -157.4, "Pacific/Kiritimati"),
            (-21.1, -175.2, "Pacific/Tongatapu"),
            (-44.0, -176.5, "Pacific/Chatham"),
            (64.7, -173.2, "Asia/Anadyr"),  # Chukotka, east of 180°
            (51.9, 177.0, None),  # sea west of the line: nothing to shift
            (40.8, -111.9, "America/Denver"),
        ],
    )
    def test_the_night_is_the_local_date_s_beside_the_date_line(
        self, chart, lat, lon, zone
    ):
        d = chart(lat=lat, lon=lon, date="2026-06-10").json()
        if zone is not None:
            assert d["timezone"] == zone
            local = dt.datetime.fromisoformat(d["start"]).astimezone(ZoneInfo(zone))
            assert local.date() == dt.date(2026, 6, 10)
            assert 10 <= local.hour <= 14
        assert d["date"] == "2026-06-10"

    def test_the_default_night_is_under_way_and_named_by_the_local_date(self, chart):
        for lat, lon in ((-13.8, -171.8), (1.9, -157.4), (40.8, -111.9), (0.0, 180.0)):
            d = chart(lat=lat, lon=lon).json()
            start = dt.datetime.fromisoformat(d["start"])
            now = dt.datetime.now(UTC)
            assert start <= now < start + dt.timedelta(days=1, seconds=5)
            # Asking for that date by name gives the same night.
            assert chart(lat=lat, lon=lon, date=d["date"]).json()["start"] == d["start"]


class TestPage:
    def test_the_page_is_served_like_the_others(self, api):
        r = api.get("/sky")
        assert r.status_code == 200
        assert r.headers["content-security-policy"] == common.CONTENT_SECURITY_POLICY
        page = r.text
        assert page.index("/static/sky_math.js") < page.index("/static/sky.js")
        for path in ("/static/sky.css", "/static/sky_math.js", "/static/sky.js"):
            assert api.get(path).status_code == 200
        assert api.get("/static/sky_stars.json").headers["content-type"] == (
            "application/json"
        )

    def test_the_page_says_where_its_data_is_from(self, api):
        page = api.get("/sky").text
        for source in (
            "Bright Star Catalogue",
            "IAU Catalog of Star Names",
            "JPL",
            "Krisciunas and Schaefer",
            "Crumey",
        ):
            assert source in page
        assert page.count("/static/logo_sky.svg") == 2  # the corner and the tab's icon
        assert api.get("/static/logo_sky.svg").status_code == 200
        # A chart nobody can see is described in words.
        assert 'role="img"' in page and 'id="up"' in page

    def test_the_page_uses_the_site_s_search_and_address(self, api):
        js = api.get("/static/sky.js").text
        assert '"/api/public/locate?q="' in js and "navigator.geolocation" in js
        assert '"#" + lat + "," + lon' in js  # the same "#lat,lon" as the map
        assert '"/#" + data.lat + "," + data.lon' in js
