import math
import unittest

from ice_climb_rank.melt_age_rerank import MeltAgeRerankService, MeltRerankPolicy
from ice_climb_rank.pitch_safety_ranker.contracts import PitchRankItem
from ice_climb_rank.sun_melt_adjudication import (
    SunMeltAdjudicator,
    SunThermalPolicy,
    altitude_thermal_delta_c,
    normalize_aspect,
    thickness_bearing_factor,
)


def _pitch(
    pitch_id: str,
    safety_prob: float,
    ice_age_hours: float,
    aspect: str = "N",
    thickness: float | None = None,
    elevation: float | None = None,
    delam: float = 0.05,
) -> PitchRankItem:
    return PitchRankItem(
        pitch_id=pitch_id,
        wi_grade="WI4",
        ice_style="PURE_ICE",
        slope_bucket="STEEP_60_75",
        ice_condition="SOLID_BLUE",
        aspect=aspect,
        ice_age_hours=ice_age_hours,
        delamination_risk=delam,
        solar_melt_windows=(),
        raw_logit=1.0,
        safety_prob=safety_prob,
        rank_index=1,
        valid=True,
        crag_sector="测试沟",
        elevation_m=elevation,
        ice_thickness_cm=thickness,
    )


class TestSunThermalFormula(unittest.TestCase):
    def test_altitude_delta_uses_freezing_minus_elevation_with_lapse(self) -> None:
        delta_m, delta_c = altitude_thermal_delta_c(
            elevation_m=3600.0, freezing_level_m=4000.0,
            lapse_rate_c_per_km=6.5, max_altitude_delta_m=600.0,
        )
        self.assertAlmostEqual(delta_m, 400.0, places=6)
        self.assertAlmostEqual(delta_c, 2.6, places=9)

    def test_pitch_at_or_above_isotherm_has_no_thermal_delta(self) -> None:
        for elev, freeze in ((4000.0, 4000.0), (4200.0, 4000.0)):
            delta_m, delta_c = altitude_thermal_delta_c(elev, freeze, 6.5, 600.0)
            self.assertEqual(delta_m, 0.0)
            self.assertEqual(delta_c, 0.0)

    def test_delta_band_is_clipped_to_configured_belt(self) -> None:
        delta_m, delta_c = altitude_thermal_delta_c(
            elevation_m=3000.0, freezing_level_m=5000.0,
            lapse_rate_c_per_km=6.5, max_altitude_delta_m=600.0,
        )
        self.assertAlmostEqual(delta_m, 600.0, places=6)
        self.assertAlmostEqual(delta_c, 3.9, places=9)

    def test_missing_elevation_is_safe_zero(self) -> None:
        delta_m, delta_c = altitude_thermal_delta_c(None, 4000.0, 6.5, 600.0)
        self.assertEqual((delta_m, delta_c), (0.0, 0.0))

    def test_thickness_bearing_allocates_penalty(self) -> None:
        bearing, code = thickness_bearing_factor(28.0, 35.0, 70.0)
        self.assertEqual((bearing, code), (1.0, "THIN_ICE_FULL_PENALTY"))
        bearing, code = thickness_bearing_factor(85.0, 35.0, 70.0)
        self.assertEqual((bearing, code), (0.0, "THICK_ICE_RELIEVED_BY_RESERVE"))
        bearing, code = thickness_bearing_factor(52.5, 35.0, 70.0)
        self.assertAlmostEqual(bearing, 0.5, places=9)
        self.assertEqual(code, "THICKNESS_GRADED_BEARING")
        bearing, code = thickness_bearing_factor(None, 35.0, 70.0)
        self.assertEqual(bearing, 1.0)
        self.assertEqual(code, "THICKNESS_UNKNOWN_CONSERVATIVE")

    def test_aspect_normalization_accepts_chinese_and_aliases(self) -> None:
        self.assertEqual(normalize_aspect(" south "), "S")
        self.assertEqual(normalize_aspect("西南"), "SW")
        self.assertEqual(normalize_aspect("向阳"), "S")
        self.assertEqual(normalize_aspect("se"), "SE")

    def test_invalid_policy_rejected(self) -> None:
        with self.assertRaises(Exception):
            SunThermalPolicy(thin_thickness_cm=70.0, resilient_thickness_cm=35.0).validate()
        with self.assertRaises(Exception):
            SunThermalPolicy(lapse_rate_c_per_km=-1.0).validate()


class TestSunMeltAdjudicationRerank(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = SunThermalPolicy()
        self.melt_policy = MeltRerankPolicy(
            freshness_half_life_hours=36.0, sun_thermal=self.policy
        )
        self.svc = MeltAgeRerankService(policy=MeltRerankPolicy(), config_hash="unit-v1")
        self.cands = [
            # Thin, recently formed sun ice: would rank falsely high without penalty.
            _pitch("THIN-SUN", 0.55, 4.0, aspect="S", thickness=28.0, elevation=3600.0),
            # Thick sun route with ample reserve: must be relieved, not squeezed out.
            _pitch("THICK-SUN", 0.52, 8.0, aspect="S", thickness=85.0, elevation=3600.0),
            # Graded thickness sun segment.
            _pitch("MID-SUN", 0.50, 6.0, aspect="SW", thickness=52.0, elevation=3600.0),
            # North-facing control at the same elevation.
            _pitch("NORTH-CTL", 0.51, 6.0, aspect="N", thickness=40.0, elevation=3600.0),
        ]

    def test_raised_isotherm_penalizes_thin_sun_and_relieves_thick_sun(self) -> None:
        res = self.svc.rerank(
            self.cands,
            "2026-01-18T02:00:00Z",
            use_cache=False,
            policy=self.melt_policy,
            config_hash="pin-hash",
            freezing_level_m=4000.0,
        )
        order = [p.pitch_id for p in res.surviving_pitches]
        # Without adjudication THIN-SUN leads; with the raised isotherm the thick
        # sun route is adjudicated relief and the thin one bears full depreciation.
        self.assertEqual(order[0], "THICK-SUN")
        self.assertLess(order.index("THICK-SUN"), order.index("THIN-SUN"))

        by_id = {p.pitch_id: p for p in res.surviving_pitches}
        thin = by_id["THIN-SUN"]
        self.assertEqual(thin.adjudication_code, "THIN_ICE_FULL_PENALTY")
        self.assertAlmostEqual(thin.thermal_delta_c, 2.6, places=6)
        self.assertAlmostEqual(thin.sun_thermal_penalty, 0.045 * 2.6, places=7)
        self.assertAlmostEqual(thin.thickness_bearing, 1.0, places=9)

        thick = by_id["THICK-SUN"]
        self.assertEqual(thick.adjudication_code, "THICK_ICE_RELIEVED_BY_RESERVE")
        self.assertEqual(thick.sun_thermal_penalty, 0.0)

        mid = by_id["MID-SUN"]
        self.assertEqual(mid.adjudication_code, "THICKNESS_GRADED_BEARING")
        self.assertAlmostEqual(mid.thickness_bearing, (70.0 - 52.0) / (70.0 - 35.0), places=6)
        self.assertGreater(mid.sun_thermal_penalty, 0.0)

        north = by_id["NORTH-CTL"]
        self.assertEqual(north.adjudication_code, "NOT_SUN_FACING")
        self.assertEqual(north.sun_thermal_penalty, 0.0)

        self.assertEqual(res.config_hash, "pin-hash")
        self.assertIsNotNone(res.adjudication_report)
        self.assertEqual(set(res.adjudication_report.adjudicated_pitch_ids), {"THIN-SUN", "MID-SUN"})

    def test_penalty_scales_with_altitude_temperature_difference(self) -> None:
        thin = _pitch("THIN-SUN", 0.55, 4.0, aspect="S", thickness=20.0, elevation=3600.0)
        for freezing, expected_penalty in ((3800.0, 0.045 * 1.3), (4000.0, 0.045 * 2.6)):
            res = self.svc.rerank(
                [thin], "2026-01-18T02:00:00Z", use_cache=False,
                policy=self.melt_policy, config_hash=f"h-{freezing}",
                freezing_level_m=freezing,
            )
            line = res.surviving_pitches[0]
            self.assertAlmostEqual(line.sun_thermal_penalty, expected_penalty, places=7)

    def test_low_isotherm_triggers_no_altitude_penalty(self) -> None:
        res = self.svc.rerank(
            self.cands,
            "2026-01-18T02:00:00Z",
            use_cache=False,
            policy=self.melt_policy,
            config_hash="pin-low",
            freezing_level_m=3500.0,
        )
        by_id = {p.pitch_id: p for p in res.surviving_pitches}
        for pid, line in by_id.items():
            self.assertEqual(line.sun_thermal_penalty, 0.0, pid)
        # With no thermal penalty the freshly formed thin ice is legitimately top.
        self.assertEqual(res.surviving_pitches[0].pitch_id, "THIN-SUN")
        self.assertEqual(by_id["THIN-SUN"].adjudication_code, "NO_ALTITUDE_THERMAL_DELTA")

    def test_legacy_call_without_freezing_context_keeps_exact_score_shape(self) -> None:
        legacy_policy = MeltRerankPolicy(freshness_half_life_hours=24.0)
        svc = MeltAgeRerankService(policy=legacy_policy, config_hash="legacy")
        res = svc.rerank(self.cands, "2026-01-18T02:00:00Z", use_cache=False)
        self.assertIsNone(res.adjudication_report)
        thin = next(p for p in res.surviving_pitches if p.pitch_id == "THIN-SUN")
        self.assertEqual(thin.sun_thermal_penalty, 0.0)
        self.assertEqual(thin.adjudication_code, "SUN_THERMAL_NOT_APPLIED")
        # Fresh thin ice still wins on the legacy freshness/safety formula.
        self.assertEqual(res.surviving_pitches[0].pitch_id, "THIN-SUN")

    def test_adjudicator_rejects_bad_policy(self) -> None:
        with self.assertRaises(Exception):
            SunMeltAdjudicator(SunThermalPolicy(penalty_coef_per_c=-0.1))


if __name__ == "__main__":
    unittest.main()
