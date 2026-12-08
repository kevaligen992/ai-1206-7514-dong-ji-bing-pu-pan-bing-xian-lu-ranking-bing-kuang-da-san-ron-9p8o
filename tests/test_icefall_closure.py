import tempfile
import unittest
from pathlib import Path

from ice_climb_rank.crag_wal_store import CragWalStore
from ice_climb_rank.icefall_closure import (
    ClosureOrderError,
    IcefallClosureRegistry,
)
from ice_climb_rank import IceClimbPipeline


def _pitch(pitch_id: str, sector: str = "朝阳沟", aspect: str = "S") -> dict:
    return {
        "pitch_id": pitch_id,
        "crag_sector": sector,
        "aspect": aspect,
        "wi_grade": "WI4",
        "ice_style": "PURE_ICE",
        "slope_bucket": "STEEP_60_75",
        "ice_condition": "SOLID_BLUE",
        "ice_thickness_cm": 50.0,
        "ice_surface_temp_c": -8.0,
        "slope_angle_deg": 70.0,
        "elevation_m": 3600.0,
        "candlestick_ratio": 0.1,
        "delamination_risk": 0.08,
        "ice_age_hours": 8.0,
        "solar_melt_windows": [],
    }


class TestIcefallClosureRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "closure.sqlite"
        self.store = CragWalStore(self.db)
        self.registry = IcefallClosureRegistry(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_pitch_sector_aspect_and_all_scopes(self) -> None:
        pitches = [
            _pitch("P1", sector="朝阳沟", aspect="S"),
            _pitch("P2", sector="燕子岩", aspect="N"),
            _pitch("P3", sector="朝阳沟", aspect="SW"),
        ]
        r1 = self.registry.register_order({
            "order_id": "C-PITCH", "scope_type": "PITCH", "targets": ["P1"],
            "issued_at_utc": "2026-01-18T01:00:00Z",
        })
        self.assertEqual(r1.closure_version, 1)
        report = self.registry.enforce(pitches)
        self.assertEqual(report.closed_pitch_ids, ("P1",))

        self.registry.register_order({
            "order_id": "C-SECTOR", "scope_type": "SECTOR", "targets": ["燕子岩"],
            "issued_at_utc": "2026-01-18T01:10:00Z",
        })
        report = self.registry.enforce(pitches)
        self.assertEqual(set(report.closed_pitch_ids), {"P1", "P2"})
        decision_p2 = report.decision_for("P2")
        self.assertIn("C-SECTOR", decision_p2.matched_order_ids)
        self.assertEqual(decision_p2.reason_code, "ICEFALL_CLOSURE_ORDER_EXCLUDED")

        self.registry.register_order({
            "order_id": "C-ASPECT", "scope_type": "ASPECT", "targets": ["SW"],
            "issued_at_utc": "2026-01-18T01:20:00Z",
        })
        report = self.registry.enforce(pitches)
        self.assertEqual(set(report.closed_pitch_ids), {"P1", "P2", "P3"})

        self.registry.register_order({
            "order_id": "C-ALL", "scope_type": "ALL",
            "issued_at_utc": "2026-01-18T01:30:00Z",
        })
        report = self.registry.enforce([_pitch("P-X", sector="随便", aspect="E")])
        self.assertEqual(report.closed_pitch_ids, ("P-X",))

    def test_validation_and_idempotent_registration(self) -> None:
        with self.assertRaises(ClosureOrderError) as ctx:
            self.registry.register_order({"order_id": "", "scope_type": "PITCH", "targets": ["P1"]})
        self.assertEqual(ctx.exception.code, "INVALID_CLOSURE_ORDER")

        with self.assertRaises(ClosureOrderError):
            self.registry.register_order({"order_id": "C-BAD", "scope_type": "WEIRD", "targets": ["P1"]})

        with self.assertRaises(ClosureOrderError):
            self.registry.register_order({"order_id": "C-EMPTY", "scope_type": "PITCH", "targets": []})

        first = self.registry.register_order({
            "order_id": "C-DUP", "scope_type": "PITCH", "targets": ["P1"],
            "issued_at_utc": "2026-01-18T01:00:00Z",
        })
        second = self.registry.register_order({
            "order_id": "C-DUP", "scope_type": "PITCH", "targets": ["P1"],
            "issued_at_utc": "2026-01-18T09:00:00Z",  # redelivery with newer stamp
        })
        self.assertFalse(first.duplicate)
        self.assertTrue(second.duplicate)
        self.assertEqual(second.seq_no, first.seq_no)
        self.assertEqual(self.registry.snapshot().closure_version, 1)
        self.assertTrue(self.registry.verify_chain()["valid"])

    def test_late_record_is_appended_and_marked_out_of_order(self) -> None:
        self.registry.register_order({
            "order_id": "C-NEW", "scope_type": "PITCH", "targets": ["P1"],
            "issued_at_utc": "2026-01-18T08:00:00Z",
            "received_at_utc": "2026-01-18T08:05:00Z",
        })
        late = self.registry.register_order({
            "order_id": "C-LATE", "scope_type": "SECTOR", "targets": ["朝阳沟"],
            "issued_at_utc": "2026-01-01T00:00:00Z",  # late record with old issuance
            "received_at_utc": "2026-01-18T09:00:00Z",
        })
        self.assertTrue(late.late_arrival)
        self.assertEqual(late.closure_version, 2)
        snap = self.registry.snapshot()
        self.assertEqual([o.order_id for o in snap.orders], ["C-NEW", "C-LATE"])
        report = self.registry.enforce([_pitch("P1"), _pitch("P2", sector="燕子岩")])
        self.assertEqual(set(report.closed_pitch_ids), {"P1"})
        self.assertTrue(self.registry.verify_chain()["valid"])

    def test_closures_persist_across_registry_instances(self) -> None:
        self.registry.register_order({
            "order_id": "C-PERSIST", "scope_type": "PITCH", "targets": ["P1"],
            "issued_at_utc": "2026-01-18T01:00:00Z",
        })
        store2 = CragWalStore(self.db)
        try:
            registry2 = IcefallClosureRegistry(store2)
            snap = registry2.snapshot()
            self.assertEqual(snap.closure_version, 1)
            self.assertEqual(snap.orders[0].order_id, "C-PERSIST")
        finally:
            store2.close()


class TestClosurePipelineIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "pipe_closure.sqlite")
        self.pipe = IceClimbPipeline(vault_db_path=self.db)
        self.cands = [
            _pitch("SUN-THIN", sector="朝阳沟", aspect="S", ),
            _pitch("NORTH-1", sector="北壁", aspect="N"),
        ]
        # Differentiate thickness so adjudication has a stable story.
        self.cands[0]["ice_thickness_cm"] = 26.0
        self.cands[0]["ice_age_hours"] = 4.0
        self.req = {
            "guide_id": "G-CLOSURE-IT", "max_wi_grade": "WI7",
            "style_preference": "ALPINE_ANY", "freezing_level_m": 4000.0,
            "climb_time_utc": "2026-01-18T02:00:00Z", "top_k": 10,
        }

    def tearDown(self) -> None:
        self.pipe.close()
        self.tmp.cleanup()

    def test_closure_arrival_excludes_from_new_schedules_and_journal(self) -> None:
        before = self.pipe.rank_pitches(self.req, candidates=self.cands, fit_custom_baseline=True)
        self.assertIn("SUN-THIN", [p["pitch_id"] for p in before["final_schedule"]])

        receipt = self.pipe.register_closure_order({
            "order_id": "CL-IT-1", "scope_type": "PITCH", "targets": ["SUN-THIN"],
            "issued_at_utc": "2026-01-18T01:00:00Z", "reason": "落冰封闭",
        })
        self.assertEqual(receipt.closure_version, 1)

        after = self.pipe.rank_pitches(self.req, candidates=self.cands, fit_custom_baseline=True)
        self.assertNotIn("SUN-THIN", [p["pitch_id"] for p in after["final_schedule"]])
        closure_ids = {e["pitch_id"]: e for e in after["closure_exclusions"]}
        self.assertIn("SUN-THIN", closure_ids)
        self.assertEqual(closure_ids["SUN-THIN"]["reason_code"], "ICEFALL_CLOSURE_ORDER_EXCLUDED")
        self.assertIn("CL-IT-1", closure_ids["SUN-THIN"]["matched_order_ids"])
        meta = after["journal_entry"]["payload"]["metadata"]
        self.assertIn("SUN-THIN", meta["closure_excluded_ids"])
        self.assertEqual(meta["closure_version"], 1)
        self.assertTrue(self.pipe.verify_journal().valid)

    def test_already_issued_schedule_is_released_without_closed_segments(self) -> None:
        issued = self.pipe.rank_pitches(self.req, candidates=self.cands, fit_custom_baseline=True)
        original_ids = [p["pitch_id"] for p in issued["final_schedule"]]
        self.assertIn("NORTH-1", original_ids)

        self.pipe.register_closure_order({
            "order_id": "CL-RELEASE", "scope_type": "PITCH", "targets": ["NORTH-1"],
            "issued_at_utc": "2026-01-18T03:00:00Z",
        })
        released = self.pipe.release_issued_schedule(issued)
        self.assertNotIn("NORTH-1", [p["pitch_id"] for p in released["final_schedule"]])
        self.assertIn("NORTH-1", released["release_enforcement"]["closed_pitch_ids"])
        self.assertEqual(released["release_enforcement"]["stage"], "POST_ISSUE_RELEASE")
        # The original issued document and its journal record remain immutable.
        self.assertIn("NORTH-1", [p["pitch_id"] for p in issued["final_schedule"]])
        self.assertIn("NORTH-1", issued["journal_entry"]["payload"]["top_pitch_ids"])

    def test_late_closure_record_cannot_restore_pre_closure_result(self) -> None:
        issued = self.pipe.rank_pitches(self.req, candidates=self.cands, fit_custom_baseline=True)
        self.pipe.register_closure_order({
            "order_id": "CL-A", "scope_type": "PITCH", "targets": ["SUN-THIN"],
            "issued_at_utc": "2026-01-18T05:00:00Z",
        })
        # A late record with an old issuance timestamp arrives afterwards.
        late = self.pipe.register_closure_order({
            "order_id": "CL-LATE", "scope_type": "PITCH", "targets": ["NORTH-1"],
            "issued_at_utc": "2026-01-01T00:00:00Z",
            "received_at_utc": "2026-01-18T06:00:00Z",
        })
        self.assertTrue(late.late_arrival)
        released = self.pipe.release_issued_schedule(issued)
        remaining = [p["pitch_id"] for p in released["final_schedule"]]
        self.assertNotIn("SUN-THIN", remaining)
        self.assertNotIn("NORTH-1", remaining)
        # Closure watermark only moves forward and the chain stays intact.
        self.assertEqual(self.pipe.closure_snapshot().closure_version, 2)
        self.assertTrue(self.pipe.closure_registry.verify_chain()["valid"])
        self.assertTrue(self.pipe.verify_journal().valid)

    def test_all_candidates_closed_returns_explicit_empty_order(self) -> None:
        self.pipe.register_closure_order({
            "order_id": "CL-ALL", "scope_type": "ALL",
            "issued_at_utc": "2026-01-18T01:00:00Z",
        })
        result = self.pipe.rank_pitches(self.req, candidates=self.cands, fit_custom_baseline=True)
        self.assertEqual(result["final_schedule"], [])
        self.assertEqual(result["schedule_status"], "ALL_CLOSED_BY_CLOSURE_ORDER")
        self.assertEqual(len(result["closure_exclusions"]), 2)
        order = self.pipe.issue_melt_schedule(self.req, candidates=self.cands, fit_custom_baseline=True)
        self.assertEqual(order.pitch_ids, [])
        self.assertEqual(order.status_code, "ALL_CLOSED_BY_CLOSURE_ORDER")


if __name__ == "__main__":
    unittest.main()
