"""
Unit tests for the aurora visibility scoring model (opennight.score).

Tests focus on the mathematical properties of the model:
  - boundary conditions (full overcast, clear sky, daylight, darkness)
  - monotonicity (score increases as conditions improve)
  - weight exponents (higher weight = harsher penalty)

No HTTP calls are made; all tests are purely computational.
"""

import datetime as dt
import math

import pytest

from opennight.config import Settings
from opennight.score import (
    CLOUD_LAYER_TAU,
    CLOUD_MAX_AIRMASS,
    FACTOR_NAMES,
    PRESENCE_FACTORS,
    VISIBILITY_FACTORS,
    FactorBundle,
    _darkness,
    compute_score,
    effective_cloud_cover,
    sightline_cloud_cover,
    transmittances,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _default_settings(**overrides) -> Settings:
    """Return a Settings object with valid Twilio stubs and optional overrides."""
    base = dict(
        twilio_account_sid="ACtest",
        twilio_auth_token="token",
        twilio_from_number="+10000000000",
    )
    base.update(overrides)
    return Settings(**base)


def _bundle(**overrides) -> FactorBundle:
    """
    Return a FactorBundle with ideal conditions and optional overrides.

    Ideal baseline: 100% OVATION probability, perfectly clear sky, Kp=9,
    no aerosols, high elevation, new moon, Bortle 1, dry air, flat terrain,
    full astronomical night at a high-latitude location.
    """
    base = dict(
        ovation_prob=100.0,
        kp_index=9.0,
        cloud_cover=0.0,
        aod=0.0,
        elevation_m=3000.0,
        moon_illumination=0.0,
        bortle=1.0,
        pwv_mm=5.0,
        horizon_deg=0.0,
        lat=65.0,
        lon=0.0,
        when=dt.datetime(2025, 12, 21, 0, 0, tzinfo=dt.UTC),  # winter midnight
    )
    base.update(overrides)
    return FactorBundle(**base)


def _settings() -> Settings:
    return _default_settings()


# ── Darkness gate tests ────────────────────────────────────────────────────────


class TestDarkness:
    def test_full_night(self):
        """Sun well below −18°: should return 1.0."""
        # 65°N on winter solstice at midnight – sun is far below horizon
        when = dt.datetime(2025, 12, 21, 0, 0, tzinfo=dt.UTC)
        assert _darkness(65.0, 0.0, when) == 1.0

    def test_midday(self):
        """Sun above horizon: should return 0.0."""
        when = dt.datetime(2025, 6, 21, 12, 0, tzinfo=dt.UTC)
        assert _darkness(65.0, 0.0, when) == 0.0

    def test_twilight_between_zero_and_one(self):
        """During twilight the darkness value is strictly between 0 and 1."""
        # Astronomical twilight at 52°N on the equinox ends around 20:05 UTC;
        # 19:30 UTC falls in the nautical-to-astronomical twilight window.
        when = dt.datetime(2025, 9, 21, 19, 30, tzinfo=dt.UTC)
        d = _darkness(52.0, 0.0, when)
        assert 0.0 < d < 1.0


# ── Score boundary conditions ─────────────────────────────────────────────────


class TestScoreBoundaries:
    def test_daytime_score_is_zero(self):
        """Score must be 0 when the sun is up."""
        bundle = _bundle(
            lat=52.0,
            lon=0.0,
            when=dt.datetime(2025, 6, 21, 12, 0, tzinfo=dt.UTC),
        )
        result = compute_score(bundle, _settings())
        assert result.visibility_score == 0.0

    def test_total_overcast_score_is_zero(self):
        """100% cloud cover means zero transmittance → score = 0."""
        bundle = _bundle(cloud_cover=100.0)
        result = compute_score(bundle, _settings())
        assert result.visibility_score == 0.0

    def test_zero_ovation_score_is_zero(self):
        """Zero OVATION probability → no aurora → score = 0."""
        bundle = _bundle(ovation_prob=0.0)
        result = compute_score(bundle, _settings())
        assert result.visibility_score == 0.0

    def test_ideal_conditions_score_high(self):
        """Under ideal conditions the score should be well above the default 30 threshold."""
        bundle = _bundle()
        result = compute_score(bundle, _settings())
        assert result.visibility_score > 60.0

    def test_score_bounded_0_to_100(self):
        """Score must always be in [0, 100]."""
        bundle = _bundle()
        result = compute_score(bundle, _settings())
        assert 0.0 <= result.visibility_score <= 100.0


# ── Monotonicity tests ────────────────────────────────────────────────────────


class TestMonotonicity:
    def test_more_cloud_lowers_score(self):
        s = _settings()
        low = compute_score(_bundle(cloud_cover=10.0), s).visibility_score
        high = compute_score(_bundle(cloud_cover=80.0), s).visibility_score
        assert low > high

    def test_higher_ovation_raises_score(self):
        s = _settings()
        low = compute_score(_bundle(ovation_prob=10.0), s).visibility_score
        high = compute_score(_bundle(ovation_prob=90.0), s).visibility_score
        assert high > low

    def test_higher_kp_raises_score(self):
        s = _settings()
        low = compute_score(_bundle(kp_index=0.0), s).visibility_score
        high = compute_score(_bundle(kp_index=7.0), s).visibility_score
        assert high > low

    def test_higher_aod_lowers_score(self):
        s = _settings()
        low = compute_score(_bundle(aod=0.1), s).visibility_score
        high = compute_score(_bundle(aod=2.0), s).visibility_score
        assert low > high

    def test_full_moon_lowers_score(self):
        s = _settings()
        new = compute_score(_bundle(moon_illumination=0.0), s).visibility_score
        full = compute_score(_bundle(moon_illumination=1.0), s).visibility_score
        assert new > full

    def test_high_bortle_lowers_score(self):
        s = _settings()
        dark = compute_score(_bundle(bortle=1.0), s).visibility_score
        city = compute_score(_bundle(bortle=9.0), s).visibility_score
        assert dark > city


# ── Weight exponent tests ─────────────────────────────────────────────────────


class TestWeights:
    def test_higher_cloud_weight_increases_penalty(self):
        """Doubling the cloud weight should lower the score when clouds are present."""
        bundle = _bundle(cloud_cover=50.0)
        low_w = compute_score(
            bundle, _default_settings(weight_cloud=0.5)
        ).visibility_score
        high_w = compute_score(
            bundle, _default_settings(weight_cloud=3.0)
        ).visibility_score
        assert low_w > high_w

    def test_zero_weight_disables_factor(self):
        """Setting weight=0 for a factor should make that factor irrelevant."""
        s_without = _default_settings(weight_moon=0.0)
        full_moon = _bundle(moon_illumination=1.0)
        new_moon = _bundle(moon_illumination=0.0)

        # With weight=0, moon illumination should not change the score.
        score_full = compute_score(full_moon, s_without).visibility_score
        score_new = compute_score(new_moon, s_without).visibility_score
        assert abs(score_full - score_new) < 1e-6


# ── Breakdown fields ──────────────────────────────────────────────────────────


class TestBreakdown:
    def test_all_factors_in_0_1(self):
        """Every intermediate factor in ScoreBreakdown must be in [0, 1]."""
        result = compute_score(_bundle(), _settings())
        for field in (
            "f_dark",
            "f_ovation",
            "f_kp",
            "f_cloud",
            "f_aod",
            "f_elev",
            "f_moon",
            "f_lp",
            "f_pwv",
            "f_horiz",
        ):
            val = getattr(result, field)
            assert 0.0 <= val <= 1.0, f"{field}={val} out of [0, 1]"


# ── Cloud transmission model ──────────────────────────────────────────────────


class TestCloudTransmission:
    """Layered Beer-Lambert cloud model (effective opaque cover)."""

    def test_clear_sky_is_zero(self):
        assert effective_cloud_cover(0, 0, 0, 0, elevation_deg=90) == 0.0

    def test_low_overcast_is_opaque(self):
        assert effective_cloud_cover(100, 0, 0, 100, elevation_deg=90) == pytest.approx(
            100.0, abs=0.01
        )

    def test_cirrus_obscures_far_less_than_stratus(self):
        cirrus = effective_cloud_cover(0, 0, 100, 100, elevation_deg=90)
        stratus = effective_cloud_cover(100, 0, 0, 100, elevation_deg=90)
        # Overcast cirrus at the zenith: 1 - exp(-0.4) = 33 % effective.
        assert cirrus == pytest.approx(
            100 * (1 - math.exp(-CLOUD_LAYER_TAU["high"])), abs=0.05
        )
        assert cirrus < 0.5 * stratus

    def test_layer_order_low_mid_high(self):
        covers = [
            effective_cloud_cover(60, 0, 0, 60, elevation_deg=45),
            effective_cloud_cover(0, 60, 0, 60, elevation_deg=45),
            effective_cloud_cover(0, 0, 60, 60, elevation_deg=45),
        ]
        assert covers[0] >= covers[1] > covers[2]

    def test_slant_path_thickens_cirrus(self):
        zenith = effective_cloud_cover(0, 0, 100, 100, elevation_deg=90)
        low = effective_cloud_cover(0, 0, 100, 100, elevation_deg=5)
        assert low > zenith
        # Airmass is capped, so even on the horizon cirrus is not fully opaque.
        assert low == pytest.approx(
            100 * (1 - math.exp(-CLOUD_LAYER_TAU["high"] * CLOUD_MAX_AIRMASS))
        )

    def test_monotonic_in_each_layer(self):
        for i in range(3):
            prev = -1.0
            for c in (0, 25, 50, 75, 100):
                layers = [10, 10, 10]
                layers[i] = c
                eff = effective_cloud_cover(*layers, None, elevation_deg=30)
                assert eff > prev
                prev = eff

    def test_never_exceeds_total_cover(self):
        # Random overlap of 50 % low + 50 % mid is ~75 %, but the model says 50 % total.
        assert effective_cloud_cover(50, 50, 0, 50, elevation_deg=90) == pytest.approx(
            50.0
        )

    def test_missing_layers_fall_back_to_total(self):
        assert effective_cloud_cover(None, None, None, 70) == 70.0

    def test_bounded(self):
        for args in [(100, 100, 100, 100), (0, 0, 0, 0), (150, -5, 30, None)]:
            assert 0.0 <= effective_cloud_cover(*args, elevation_deg=10) <= 100.0

    def test_sightline_blend_kept(self):
        """Overhead at the zenith, poleward at the horizon — as before."""
        overhead = (100, 0, 0, 100)
        poleward = (0, 0, 0, 0)
        assert sightline_cloud_cover(overhead, poleward, 90.0) == pytest.approx(
            100.0, abs=0.01
        )
        assert sightline_cloud_cover(overhead, poleward, 0.0) == pytest.approx(0.0)
        mid = sightline_cloud_cover(overhead, poleward, 30.0)
        assert mid == pytest.approx(50.0, abs=0.01)  # sin(30 deg) = 0.5

    def test_cirrus_night_scores_higher_than_stratus_night(self):
        cirrus = sightline_cloud_cover((0, 0, 80, 80), (0, 0, 80, 80), 20.0)
        stratus = sightline_cloud_cover((80, 0, 0, 80), (80, 0, 0, 80), 20.0)
        s = _settings()
        assert (
            compute_score(_bundle(cloud_cover=cirrus), s).visibility_score
            > compute_score(_bundle(cloud_cover=stratus), s).visibility_score
        )


# ── Conditional structure: P(see) = P(present) × P(visible | present) ─────────


class TestConditionalStructure:
    def _mixed(self, **kw):
        base = dict(
            ovation_prob=60.0,
            kp_index=4.0,
            cloud_cover=30.0,
            aod=0.2,
            elevation_m=1300.0,
            moon_illumination=0.4,
            bortle=4.0,
            pwv_mm=15.0,
            horizon_deg=3.0,
        )
        base.update(kw)
        return _bundle(**base)

    def test_groups_partition_the_factors(self):
        assert PRESENCE_FACTORS[0] == "ovation"
        assert set(PRESENCE_FACTORS) | set(VISIBILITY_FACTORS) == set(FACTOR_NAMES)
        assert not set(PRESENCE_FACTORS) & set(VISIBILITY_FACTORS)

    def test_score_is_product_of_the_two_terms(self):
        r = compute_score(self._mixed(), _settings())
        assert 0.0 < r.p_present < 1.0 and 0.0 < r.p_visible < 1.0
        assert r.visibility_score == pytest.approx(100 * r.p_present * r.p_visible)

    def test_equals_the_flat_weighted_product(self):
        """Grouping must not change the number: same nine-factor product as before."""
        s = _settings()
        b = self._mixed()
        r = compute_score(b, s)
        t = transmittances(b)
        flat = r.f_dark
        for name in FACTOR_NAMES:
            flat *= t[name] ** getattr(s, f"weight_{name}")
        assert r.visibility_score == pytest.approx(100 * flat, rel=1e-12)

    def test_presence_ignores_the_sky(self):
        s = _settings()
        clear = compute_score(self._mixed(cloud_cover=0.0), s)
        cloudy = compute_score(self._mixed(cloud_cover=90.0), s)
        assert clear.p_present == cloudy.p_present
        assert cloudy.p_visible < clear.p_visible

    def test_visibility_ignores_the_aurora(self):
        s = _settings()
        quiet = compute_score(self._mixed(ovation_prob=5.0, kp_index=1.0), s)
        storm = compute_score(self._mixed(ovation_prob=95.0, kp_index=8.0), s)
        assert quiet.p_visible == storm.p_visible
        assert quiet.p_present < storm.p_present

    def test_daylight_zeroes_visibility_not_presence(self):
        noon = dt.datetime(2025, 6, 21, 12, 0, tzinfo=dt.UTC)
        r = compute_score(self._mixed(lat=40.0, when=noon), _settings())
        assert r.p_visible == 0.0 and r.visibility_score == 0.0
        assert r.p_present > 0.0

    def test_public_fields_unchanged(self):
        r = compute_score(self._mixed(), _settings())
        for name in (
            "visibility_score",
            "f_dark",
            "probability",
            "is_calibrated",
            "heuristic_score",
            *(f"f_{n}" for n in FACTOR_NAMES),
        ):
            assert hasattr(r, name)


# ── Poleward horizon is charged once (in the geometry), not twice ─────────────


class TestHorizonNotDoubleCounted:
    def test_default_horizon_weight_is_zero(self):
        assert Settings(_env_file=None).weight_horiz == 0.0

    def test_horizon_factor_reported_but_not_multiplied(self):
        s = Settings(_env_file=None)
        flat = compute_score(_bundle(horizon_deg=0.0), s)
        ridge = compute_score(_bundle(horizon_deg=8.0), s)
        assert ridge.f_horiz < flat.f_horiz == 1.0
        assert ridge.visibility_score == flat.visibility_score

    def test_ridge_still_lowers_the_score_through_geometry(self):
        """Same oval, flat vs 12° poleward ridge: the loss comes via f_ovation."""
        from opennight import geometry

        s = Settings(_env_file=None)
        distances = geometry.sample_distances(geometry.DEFAULT_EMISSION_M)
        profile = [(d, 90.0 if d > 500e3 else 5.0) for d in distances]
        scores = []
        for h in (0.0, 12.0):
            prob, _ = geometry.visible_aurora(profile, horizon_deg=h)
            scores.append(
                compute_score(
                    _bundle(ovation_prob=prob, horizon_deg=h), s
                ).visibility_score
            )
        assert scores[1] < scores[0]

    def test_weight_can_be_restored(self):
        s = _default_settings(weight_horiz=0.5)
        assert (
            compute_score(_bundle(horizon_deg=8.0), s).visibility_score
            < compute_score(_bundle(horizon_deg=0.0), s).visibility_score
        )
