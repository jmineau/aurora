"""The faintest star at the zenith: the model against published cases, and the two pages that use it."""

import datetime as dt

import pytest

from opennight.public import limiting_magnitude as lm
from opennight.public import meteors, sky

UTC = dt.UTC


class TestBrightness:
    def test_units_go_both_ways(self):
        assert lm._sqm(lm._nanolamberts(21.3)) == pytest.approx(21.3)

    def test_sky_glow_is_the_table_the_raster_was_built_with(self):
        assert (lm.sky_glow(1.0), lm.sky_glow(4.0), lm.sky_glow(9.0)) == (
            22.0,
            21.3,
            17.5,
        )

    def test_moonlight_matches_the_published_example(self):
        """Check specsim's example: sky 20° and moon 70° from the zenith, 50° apart, phase 0.25, k = 0.15."""
        nl = lm.moonlight(20.0, 70.0, 50.0, 45.0, extinction=0.15)
        assert lm._sqm(nl) == pytest.approx(19.855, abs=0.001)

    def test_moonlight_matches_krisciunas_and_schaefer(self):
        """
        Their model in nanolamberts, worked by hand for the zenith and a full moon 60° up.

        f(30°) = 10^5.36 · 1.81 + 10^5.4 = 665,840; I* = 10^(-0.4 · 3.84);
        X(30°) = 1.147; k = 0.2: B = 2640 nL.
        """
        assert lm.moonlight(0.0, 30.0, 30.0, 0.0) == pytest.approx(2640, rel=0.01)

    def test_twilight_is_patat_s_fit_less_its_night_level(self):
        # Patat et al. (2006): the zenith is at 19.7 mag/arcsec² with the sun 12° down.
        assert lm._twilight_sqm(-12.0) == pytest.approx(19.67, abs=0.01)
        assert lm._twilight(-16.0) == 0.0 and lm._twilight(-15.9) > 0.0


class TestLimitingMagnitudes:
    def test_a_natural_sky_reaches_the_magnitude_zhr_is_defined_for(self):
        assert lm.limiting_magnitudes(1.0, -90, -90, 180) == (6.5, 6.5, 6.5)

    def test_light_pollution_only_takes_away(self):
        lms = [lm.limiting_magnitudes(b, -90, -90, 180)[0] for b in range(1, 10)]
        assert lms == sorted(lms, reverse=True) and lms[-1] < 5.5
        # Crumey's table for a typical observer (F = 2): 5.0 at 18.5 mag/arcsec²
        # and 6.0 at 21.5.  Here F is 1.56, so 0.27 magnitudes more.
        assert lm._limiting_magnitude(lm._nanolamberts(18.5)) == (
            pytest.approx(5.0 + 0.27, abs=0.06)
        )
        assert lm._limiting_magnitude(lm._nanolamberts(21.5)) == (
            pytest.approx(6.0 + 0.27, abs=0.06)
        )

    def test_moonlight(self):
        dark, full, _ = lm.limiting_magnitudes(1.0, -90, 60, 0)
        assert (
            dark == 6.5 and 4.5 < full < 5.5
        )  # a high full moon costs over a magnitude
        quarter = lm.limiting_magnitudes(1.0, -90, 60, 90)[1]
        low = lm.limiting_magnitudes(1.0, -90, 10, 0)[1]
        assert full < quarter < dark and full < low < dark
        # A moon below the horizon, or a new one, costs nothing.
        assert lm.limiting_magnitudes(1.0, -90, -5, 0)[1] == 6.5
        assert lm.limiting_magnitudes(1.0, -90, 60, 180)[1] > 6.45
        # Under a city sky the same moon matters less.
        city = lm.limiting_magnitudes(8.0, -90, 60, 0)
        assert city[0] - city[1] < dark - full

    def test_twilight_only_ever_hides_stars(self):
        night = lm.limiting_magnitudes(1.0, -18, -90, 180)[2]
        nautical = lm.limiting_magnitudes(1.0, -12, -90, 180)[2]
        civil = lm.limiting_magnitudes(1.0, -6, -90, 180)[2]
        assert night == 6.5 and civil < nautical < night
        # Through sunset and into the day too, where the fit is beyond its measurements.
        limits = [
            lm.limiting_magnitudes(3.0, alt, -90, 180)[2] for alt in range(-18, 91)
        ]
        assert limits == sorted(limits, reverse=True) and limits[-1] < -10


class TestThePagesAgree:
    """The meteor page and the sky chart agree on the faintest star for a place and a moment, to about 0.1."""

    @pytest.mark.parametrize(
        "place, now",
        [
            # Edinburgh in August, new moon: the first dark hour has the sun 8° down.
            ((56.0, -3.2), dt.datetime(2026, 8, 12, 12, tzinfo=UTC)),
            # Salt Lake City under the full moon of 26 October 2026.
            ((40.8, -111.9), dt.datetime(2026, 10, 25, 20, tzinfo=UTC)),
        ],
    )
    def test_through_a_night(self, place, now):
        # From where twilight was measured.  Nearer the horizon the meteor page's
        # sun is lifted by refraction, up to half a degree, and it counts nothing there.
        hours = [h for h in meteors.report(*place, now, 3.0).hours if h.sun_alt <= -5]
        assert min(h.sun_alt for h in hours) < -18 < -9 < max(h.sun_alt for h in hours)
        for h in hours:
            step = sky.step(*place, h.time, 3.0, sky.ephemeris(h.time))
            # The pages work out the sun and the moon with different series, and
            # the meteor page rounds to a tenth.
            assert step.limit == pytest.approx(h.limiting_magnitude, abs=0.1), h.time
