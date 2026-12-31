"""
Tests for the aurora viewing geometry (opennight.geometry).

Pure math — the scientific core of the poleward-sampling model.  Also covers the
OVATION poleward-profile sampler using a synthetic interpolator (no network).
"""

import functools
import math
from itertools import pairwise

import numpy as np
import pytest
from scipy.interpolate import RegularGridInterpolator

from opennight import geometry
from opennight.factors.ovation import sample_poleward_profile, sample_profiles


class TestElevationAngle:
    def test_overhead_is_90(self):
        assert geometry.elevation_angle(0.0) == pytest.approx(90.0)

    def test_decreases_with_distance(self):
        angles = [geometry.elevation_angle(d) for d in (0, 100e3, 300e3, 600e3, 900e3)]
        assert all(a > b for a, b in pairwise(angles))

    def test_zero_at_geometric_horizon(self):
        d_max = geometry.max_visible_distance()
        assert geometry.elevation_angle(d_max) == pytest.approx(0.0, abs=1e-6)

    def test_negative_beyond_horizon(self):
        d_max = geometry.max_visible_distance()
        assert geometry.elevation_angle(d_max * 1.2) < 0.0

    def test_higher_emission_visible_farther(self):
        assert geometry.max_visible_distance(400e3) > geometry.max_visible_distance(
            110e3
        )

    def test_horizon_distance_magnitude(self):
        # ~1180 km for a 110 km emission height.
        assert 1_100e3 < geometry.max_visible_distance(110e3) < 1_250e3


class TestPoleward:
    def test_north_increases_latitude(self):
        lat2, lon2 = geometry.destination_point(45.0, -110.0, 0.0, 111_000)
        assert lat2 == pytest.approx(46.0, abs=0.05)  # ~1° per 111 km
        assert lon2 == pytest.approx(-110.0, abs=1e-6)  # due north keeps longitude

    def test_south_decreases_latitude(self):
        lat2, _ = geometry.destination_point(-45.0, 0.0, 180.0, 111_000)
        assert lat2 == pytest.approx(-46.0, abs=0.05)

    def test_destination_distance_roundtrip(self):
        lat1, lon1 = 40.0, -111.0
        lat2, lon2 = geometry.destination_point(lat1, lon1, 0.0, 500_000)
        # Haversine back to the origin should recover ~500 km.
        p1, p2 = map(math.radians, (lat1, lat2))
        dphi = p2 - p1
        dlam = math.radians(lon2 - lon1)
        a = (
            math.sin(dphi / 2) ** 2
            + math.cos(p1) * math.cos(p2) * math.sin(dlam / 2) ** 2
        )
        d = 2 * geometry.R_EARTH_M * math.asin(math.sqrt(a))
        assert d == pytest.approx(500_000, rel=1e-3)

    def test_initial_bearing_cardinals(self):
        assert geometry.initial_bearing(0, 0, 10, 0) == pytest.approx(0.0)  # due N
        assert geometry.initial_bearing(0, 0, 0, 10) == pytest.approx(90.0)  # due E
        assert geometry.initial_bearing(0, 0, 0, -10) == pytest.approx(270.0)  # due W

    def test_geomagnetic_bearing_western_us_is_east_of_north(self):
        # From Utah the geomagnetic pole (~-72.7 lon) is east of north.
        b = geometry.geomagnetic_pole_bearing(41.68, -112.71)
        assert 0.0 < b < 45.0

    def test_geomagnetic_bearing_east_of_pole_is_west_of_north(self):
        # London is east of the pole's longitude, so the bearing tips west of north.
        b = geometry.geomagnetic_pole_bearing(51.5, -0.13)
        assert 315.0 < b < 360.0

    def test_geomagnetic_bearing_on_pole_meridian_is_due_north(self):
        # Same longitude as the north geomagnetic pole -> straight north.
        b = geometry.geomagnetic_pole_bearing(30.0, geometry.NORTH_GEOMAGNETIC_POLE[1])
        assert b == pytest.approx(0.0, abs=0.5)

    def test_geomagnetic_bearing_southern_hemisphere_points_south(self):
        b = geometry.geomagnetic_pole_bearing(-40.0, geometry.SOUTH_GEOMAGNETIC_POLE[1])
        assert b == pytest.approx(180.0, abs=0.5)

    def test_geomagnetic_latitude_exceeds_geographic_in_western_us(self):
        # Utah: geomagnetic latitude is higher than geographic (~48-49 vs 41.7),
        # which is why the western US sees aurora at lower geographic latitudes.
        mlat = geometry.geomagnetic_latitude(41.68, -112.71)
        assert 46.0 < mlat < 51.0
        assert mlat > 41.68

    def test_geomagnetic_latitude_at_pole_is_90(self):
        p = geometry.NORTH_GEOMAGNETIC_POLE
        assert geometry.geomagnetic_latitude(p[0], p[1]) == pytest.approx(90.0, abs=0.1)

    def test_sample_distances_span_horizon(self):
        dists = geometry.sample_distances(110e3, step_m=100e3)
        assert dists[0] == 0.0
        assert dists[-1] == pytest.approx(geometry.max_visible_distance(110e3))
        assert all(b >= a for a, b in pairwise(dists))


class TestVisibleAurora:
    def test_empty_profile(self):
        assert geometry.visible_aurora([]) == (0.0, None)

    def test_overhead_aurora_is_visible_high(self):
        prob, elev = geometry.visible_aurora([(0.0, 80.0)])
        assert prob == 80.0
        assert elev == pytest.approx(90.0)

    def test_far_aurora_below_horizon_excluded(self):
        # A strong band well beyond the geometric horizon contributes nothing.
        far = geometry.max_visible_distance() * 1.3
        prob, elev = geometry.visible_aurora([(far, 90.0)])
        assert prob == 0.0
        assert elev is None

    def test_picks_highest_visible_probability(self):
        profile = [(0.0, 5.0), (300e3, 70.0), (600e3, 40.0)]
        prob, elev = geometry.visible_aurora(profile)
        assert prob == 70.0
        assert 0.0 < elev < 90.0

    def test_terrain_horizon_gates_low_aurora(self):
        # Aurora at ~600 km sits low; a 10° ridge to the north blocks it.
        profile = [(600e3, 90.0)]
        low_elev = geometry.elevation_angle(600e3)
        assert low_elev < 10.0
        prob, _ = geometry.visible_aurora(profile, horizon_deg=10.0)
        assert prob == 0.0
        # With a flat horizon the same aurora is visible, dimmed only by the
        # clear-air extinction of its low sight line.
        prob_flat, _ = geometry.visible_aurora(profile, horizon_deg=0.0)
        assert prob_flat == pytest.approx(
            90.0 * geometry.low_elevation_attenuation(low_elev)
        )
        assert 60.0 < prob_flat < 90.0


class TestLineOfSightCloud:
    def test_overhead_at_zenith(self):
        # Aurora overhead -> overhead cloud only.
        assert geometry.line_of_sight_cloud(
            80.0, 10.0, elevation_deg=90.0
        ) == pytest.approx(80.0)

    def test_poleward_at_horizon(self):
        # Aurora on the horizon -> poleward cloud only.
        assert geometry.line_of_sight_cloud(
            80.0, 10.0, elevation_deg=0.0
        ) == pytest.approx(10.0)

    def test_unknown_elevation_leans_poleward(self):
        # Default low elevation weights the poleward sky heavily.
        val = geometry.line_of_sight_cloud(100.0, 0.0, elevation_deg=None)
        assert val < 20.0

    def test_monotonic_in_elevation(self):
        # overhead=100, poleward=0: higher aurora -> more overhead cloud counts.
        vals = [geometry.line_of_sight_cloud(100.0, 0.0, e) for e in (0, 15, 45, 90)]
        assert all(b >= a for a, b in pairwise(vals))
        assert vals[0] == pytest.approx(0.0) and vals[-1] == pytest.approx(100.0)


class TestLowElevationAttenuation:
    def test_airmass_reference_values(self):
        assert geometry.airmass(90.0) == pytest.approx(1.0, abs=1e-3)
        assert geometry.airmass(30.0) == pytest.approx(2.0, abs=0.01)
        assert geometry.airmass(10.0) == pytest.approx(5.6, abs=0.05)
        assert geometry.airmass(0.0) == pytest.approx(38.0, abs=0.5)

    def test_no_loss_at_or_above_reference(self):
        for elev in (10.0, 20.0, 45.0, 90.0):
            assert geometry.low_elevation_attenuation(elev) == 1.0

    def test_monotonic_below_reference(self):
        vals = [geometry.low_elevation_attenuation(e) for e in (0.5, 1, 2, 3, 5, 8, 10)]
        assert all(b > a for a, b in pairwise(vals))
        assert 0.0 < vals[0] < 0.1
        assert geometry.low_elevation_attenuation(5.0) == pytest.approx(0.57, abs=0.02)

    def test_prefers_a_higher_arc_over_a_slightly_stronger_horizon_arc(self):
        """A 95 % band 2° up loses to an 85 % band 12° up (it used to win)."""
        near = next(
            d
            for d in range(100_000, 1_200_000, 10_000)
            if geometry.elevation_angle(d) < 12.0
        )
        far = next(
            d
            for d in range(100_000, 1_200_000, 10_000)
            if geometry.elevation_angle(d) < 2.0
        )
        prob, elev = geometry.visible_aurora([(near, 85.0), (far, 95.0)])
        assert prob == pytest.approx(85.0)
        assert elev == pytest.approx(geometry.elevation_angle(near))

    def test_distant_arc_alone_is_heavily_discounted(self):
        far = next(
            d
            for d in range(100_000, 1_200_000, 10_000)
            if geometry.elevation_angle(d) < 2.0
        )
        prob, elev = geometry.visible_aurora([(far, 95.0)])
        assert 0.0 < prob < 25.0
        assert elev < 2.0


class TestTerrainGate:
    def test_higher_ridge_never_helps(self):
        profile = [
            (d, 80.0) for d in geometry.sample_distances(geometry.DEFAULT_EMISSION_M)
        ]
        probs = [
            geometry.visible_aurora(profile, horizon_deg=h)[0]
            for h in (0, 2, 5, 10, 20)
        ]
        assert all(b <= a for a, b in pairwise(probs))
        assert probs[0] == pytest.approx(80.0)  # overhead aurora ignores the ridge


class TestPolewardSampling:
    """The OVATION sampler walking poleward across a synthetic oval."""

    def _interp(self):
        # A probability band centred at 67°N (a poleward oval), all longitudes.
        lons = np.arange(0, 360, dtype=float)
        lats = np.arange(-90, 91, dtype=float)
        grid = np.zeros((360, 181))
        for i, la in enumerate(lats):
            grid[:, i] = 90.0 * math.exp(-((la - 67.0) ** 2) / (2 * 2.5**2))
        return RegularGridInterpolator(
            (lons, lats), grid, bounds_error=False, fill_value=0.0
        )

    async def test_live_profile_reaches_the_configured_horizon(self, monkeypatch):
        import datetime as dt

        from opennight.config import settings
        from opennight.factors import ovation

        monkeypatch.setattr(settings, "aurora_emission_km", 200.0)
        now = dt.datetime.now(dt.UTC)
        monkeypatch.setattr(ovation, "_cache", (self._interp(), now, now, now))
        result = await ovation.fetch_ovation(None, 55.0, -110.0)
        assert result.poleward_profile[-1][0] == pytest.approx(
            geometry.max_visible_distance(200e3)
        )

    def test_profile_peaks_near_the_oval(self):
        interp = self._interp()
        # Observer at 55°N: the oval (67°N) is ~1330 km poleward.
        dists = geometry.sample_distances(geometry.DEFAULT_EMISSION_M)
        profile = sample_poleward_profile(interp, 55.0, -110.0, dists)
        probs = [p for _, p in profile]
        # Overhead (55°N) is off the band -> low; a poleward sample -> high.
        assert probs[0] < 20.0
        assert max(probs) > 60.0
        # The oval at 67°N is near/just beyond the 110 km horizon (~1175 km) from
        # 55°N, so the peak visible sample sits far out, at/under that horizon.
        peak_d = max(profile, key=lambda dp: dp[1])[0]
        assert 900e3 < peak_d <= geometry.max_visible_distance()

    def test_overhead_observer_sees_it_overhead(self):
        interp = self._interp()
        dists = geometry.sample_distances(geometry.DEFAULT_EMISSION_M)
        profile = sample_poleward_profile(interp, 67.0, 20.0, dists)
        assert profile[0][1] > 80.0  # standing under the oval


class TestBestVisibleAurora:
    """Single-point side selection between poleward and equatorward profiles."""

    def test_poleward_wins_by_default(self):
        pole = [(0.0, 0.0), (300e3, 75.0)]
        eq = [(0.0, 0.0), (300e3, 20.0)]
        prob, elev, eq_won = geometry.best_visible_aurora(pole, eq)
        assert prob == pytest.approx(75.0)
        assert elev == pytest.approx(geometry.elevation_angle(300e3))
        assert eq_won is False

    def test_equatorward_wins_and_ignores_poleward_ridge(self):
        # A 12° ridge toward the pole blocks a 600 km poleward arc, not an
        # equatorward one (which takes a flat 0° horizon).
        pole = [(600e3, 90.0)]
        eq = [(600e3, 80.0)]
        prob, elev, eq_won = geometry.best_visible_aurora(pole, eq, horizon_deg=12.0)
        expected_elev = geometry.elevation_angle(600e3)
        assert prob == pytest.approx(
            80.0 * geometry.low_elevation_attenuation(expected_elev)
        )
        assert elev == pytest.approx(expected_elev)
        assert eq_won is True

    def test_overhead_tie_prefers_poleward(self):
        profile = [(0.0, 80.0)]
        prob, elev, eq_won = geometry.best_visible_aurora(profile, profile)
        assert prob == pytest.approx(80.0)
        assert elev == pytest.approx(90.0)
        assert eq_won is False

    def test_empty_equatorward_falls_back_to_poleward(self):
        pole = [(300e3, 60.0)]
        prob, elev, eq_won = geometry.best_visible_aurora(pole, [])
        assert prob == pytest.approx(60.0)
        assert elev == pytest.approx(geometry.elevation_angle(300e3))
        assert eq_won is False


class TestEquatorwardSampling:
    """Observers poleward of the oval see aurora toward the equator (issue 73)."""

    @staticmethod
    @functools.lru_cache(maxsize=8)
    def _mlat_band_interp(low_mlat: float, high_mlat: float, prob: float = 80.0):
        """Synthetic OVATION grid with *prob* in a geomagnetic-latitude band (both hemispheres)."""
        lons = np.arange(0, 361, dtype=float)
        lats = np.arange(-90, 91, dtype=float)
        grid = np.zeros((361, 181))
        for i, lo in enumerate(lons[:-1]):
            lon_signed = lo if lo < 180.0 else lo - 360.0
            for j, la in enumerate(lats):
                if (
                    low_mlat
                    <= abs(geometry.geomagnetic_latitude(la, lon_signed))
                    <= high_mlat
                ):
                    grid[i, j] = prob
        grid[360] = grid[0]
        return RegularGridInterpolator(
            (lons, lats), grid, method="linear", bounds_error=False, fill_value=0.0
        )

    @pytest.mark.parametrize(
        "lat,lon,band,min_prob",
        [
            (78.22, 15.65, (64.0, 69.0), 30.0),  # Longyearbyen (#73)
            (53.55, -113.49, (50.0, 58.0), 79.0),  # Edmonton (mlat ~60.1°, storm)
            (61.22, -149.90, (50.0, 58.0), 79.0),  # Anchorage (mlat ~61.9°, storm)
            (64.84, -147.72, (56.0, 62.0), 25.0),  # Fairbanks (storm)
            (62.45, -114.37, (56.0, 62.0), 25.0),  # Yellowknife (storm)
            (69.65, 18.96, (56.0, 62.0), 25.0),  # Tromsø (storm)
            (-77.85, 166.67, (68.0, 73.0), 25.0),  # McMurdo (S hemisphere)
        ],
    )
    def test_sites_poleward_of_oval_see_it_equatorward(self, lat, lon, band, min_prob):
        """Sites poleward of an 80 % band read 0 poleward and see it toward the equator."""
        interp = self._mlat_band_interp(*band, prob=80.0)
        dists = geometry.sample_distances(geometry.DEFAULT_EMISSION_M)
        pole, eq = sample_profiles(interp, [(lat, lon)], dists)[0]
        assert geometry.visible_aurora(pole)[0] == 0.0
        prob, elev, eq_won = geometry.best_visible_aurora(pole, eq)
        assert eq_won is True
        assert prob >= min_prob
        assert elev is not None and elev > 0.0

    @pytest.mark.parametrize(
        "lat,lon",
        [
            (40.76, -111.89),  # Salt Lake City (mlat ~47.7°)
            (51.51, -0.13),  # London (mlat ~53.4°)
            (-46.41, 168.35),  # Invercargill (mlat ~−50.3°)
        ],
    )
    def test_mid_latitude_normal_oval_keeps_poleward_result(self, lat, lon):
        """Sampling both sides everywhere does not change mid-latitude scoring on a normal oval."""
        interp = self._mlat_band_interp(58.0, 65.0, prob=80.0)
        dists = geometry.sample_distances(geometry.DEFAULT_EMISSION_M)
        pole, eq = sample_profiles(interp, [(lat, lon)], dists)[0]
        assert len(eq) == len(dists)
        prob, elev, eq_won = geometry.best_visible_aurora(pole, eq)
        assert eq_won is False
        assert (prob, elev) == geometry.visible_aurora(pole)

    def test_sample_profiles_handles_empty_and_pole_equator_inputs(self):
        interp = self._mlat_band_interp(64.0, 69.0, prob=80.0)
        dists = geometry.sample_distances(geometry.DEFAULT_EMISSION_M)
        assert sample_profiles(interp, [], dists) == []
        assert sample_profiles(interp, [(0.0, 0.0)], []) == [([], [])]
        # Equator and geomagnetic poles produce finite in-range probabilities.
        pts = [
            (0.0, 0.0),
            geometry.NORTH_GEOMAGNETIC_POLE,
            geometry.SOUTH_GEOMAGNETIC_POLE,
        ]
        out = sample_profiles(interp, pts, dists)
        assert len(out) == len(pts)
        for pole, eq in out:
            assert len(pole) == len(dists) and len(eq) == len(dists)
            assert all(0.0 <= p <= 100.0 for _, p in pole + eq)

    async def test_fetch_ovation_populates_equatorward_profile_everywhere(
        self, monkeypatch
    ):
        import datetime as dt

        from opennight.factors import ovation

        now = dt.datetime.now(dt.UTC)
        monkeypatch.setattr(
            ovation, "_cache", (self._mlat_band_interp(64.0, 69.0), now, now, now)
        )
        for lat, lon in ((78.22, 15.65), (53.55, -113.49), (40.76, -111.89)):
            res = await ovation.fetch_ovation(None, lat, lon)
            assert len(res.equatorward_profile) == len(res.poleward_profile) > 0

    def test_checker_assemble_uses_equatorward_aurora_and_ignores_poleward_ridge_and_cloud(
        self, monkeypatch
    ):
        """Northern ridge and northern cloud must not block an equatorward aurora."""
        import datetime as dt

        from opennight.checker import AuroraChecker
        from opennight.factors.aod import AODResult
        from opennight.factors.kp import KpResult
        from opennight.factors.light_pollution import LightPollutionResult
        from opennight.factors.ovation import OVATIONResult
        from opennight.factors.terrain import TerrainResult
        from opennight.factors.weather import WeatherResult

        monkeypatch.setattr(
            "opennight.checker.Calibration.load", classmethod(lambda cls, *a, **k: None)
        )
        interp = self._mlat_band_interp(64.0, 69.0, prob=80.0)
        dists = geometry.sample_distances(geometry.DEFAULT_EMISSION_M)
        lat, lon = 78.22, 15.65  # Longyearbyen, polar night in December
        when = dt.datetime(2026, 12, 15, 22, 0, tzinfo=dt.UTC)

        pole, eq = sample_profiles(interp, [(lat, lon)], dists)[0]
        ov = OVATIONResult(
            probability=0.0,
            observation_time=when,
            forecast_time=when,
            poleward_profile=pole,
            equatorward_profile=eq,
        )
        # Clear overhead, 100 % low stratus 60 km poleward, 12° ridge to the north.
        weather = WeatherResult(
            cloud_cover=0.0,
            low_cloud=0.0,
            mid_cloud=0.0,
            high_cloud=0.0,
            pwv_mm=5.0,
            cloud_cover_poleward=100.0,
            low_cloud_poleward=100.0,
            mid_cloud_poleward=0.0,
            high_cloud_poleward=0.0,
        )
        res = AuroraChecker().assemble(
            lat,
            lon,
            when,
            ov,
            KpResult(kp_index=3.0),
            weather,
            AODResult(aod=0.05),
            TerrainResult(elevation_m=50.0, horizon_deg=12.0),
            LightPollutionResult(bortle=2.0),
        )
        assert res.ovation.visible_probability is not None
        assert res.ovation.visible_probability > 30.0
        assert res.bundle.cloud_cover == pytest.approx(0.0)
        assert res.score.visibility_score > 20.0
        # The page is told which way to look.
        assert res.ovation.visible_equatorward is True
        assert res.to_dict()["aurora_equatorward"] is True

        # The same oval from 60°N is toward the pole.
        pole, eq = sample_profiles(interp, [(60.0, lon)], dists)[0]
        south = OVATIONResult(
            probability=0.0,
            observation_time=when,
            forecast_time=when,
            poleward_profile=pole,
            equatorward_profile=eq,
        )
        res = AuroraChecker().assemble(
            60.0,
            lon,
            when,
            south,
            KpResult(kp_index=3.0),
            weather,
            AODResult(aod=0.05),
            TerrainResult(elevation_m=50.0, horizon_deg=0.0),
            LightPollutionResult(bortle=2.0),
        )
        assert res.ovation.visible_probability
        assert res.to_dict()["aurora_equatorward"] is False
