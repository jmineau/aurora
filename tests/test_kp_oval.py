"""
Tests for the Kp-driven auroral-oval reconstruction (opennight.kp_oval).

Offline: the oval model is pure.
"""

import pytest

from opennight import geometry
from opennight.kp_oval import (
    modeled_poleward_profile,
    oval_probability,
)


class TestOvalProbability:
    def test_higher_kp_pushes_oval_equatorward(self):
        # At a fixed mid-latitude, more Kp -> higher presence probability.
        low = oval_probability(50.0, kp=1.0)
        high = oval_probability(50.0, kp=7.0)
        assert high > low

    def test_higher_maglat_more_probable(self):
        assert oval_probability(60.0, kp=3.0) > oval_probability(45.0, kp=3.0)

    def test_bounded_0_100(self):
        for mlat in (20, 45, 60, 80):
            for kp in (0, 3, 6, 9):
                assert 0.0 <= oval_probability(mlat, kp) <= 100.0

    def test_at_boundary_is_about_half(self):
        # Boundary at Kp 6 is 66 - 2.5*6 = 51 deg maglat -> ~50%.
        assert oval_probability(51.0, kp=6.0) == pytest.approx(50.0, abs=1.0)


class TestModeledProfile:
    def test_storm_beats_quiet_for_midlat_site(self):
        dists = geometry.sample_distances(geometry.DEFAULT_EMISSION_M)
        quiet = modeled_poleward_profile(41.68, -112.71, kp=1.0, distances=dists)
        storm = modeled_poleward_profile(41.68, -112.71, kp=7.0, distances=dists)
        # The best (poleward) probability should be much higher during the storm.
        assert max(p for _, p in storm) > max(p for _, p in quiet)

    def test_probability_rises_poleward(self):
        dists = geometry.sample_distances(geometry.DEFAULT_EMISSION_M)
        prof = modeled_poleward_profile(41.68, -112.71, kp=5.0, distances=dists)
        assert (
            prof[-1][1] > prof[0][1]
        )  # farther poleward -> higher maglat -> more likely
