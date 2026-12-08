import json
import math
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ice_climb_rank import IceClimbPipeline
from ice_climb_rank.cli import run_cli
from ice_climb_rank.melt_age_rerank import MeltAgeRerankService, MeltRerankPolicy
from ice_climb_rank.pitch_safety_ranker.contracts import PitchRankItem
from ice_climb_rank.server import create_server
from ice_climb_rank.sun_melt_adjudication import SunThermalPolicy
from ice_climb_rank.icefall_schedule import SCHEDULE_KIND


def _candidates() -> list[dict]:
    return [
        {
            "pitch_id": "THIN-SUN", "name": "薄冰向阳", "crag_sector": "朝阳沟",
            "wi_grade": "WI4", "ice_style": "PURE_ICE", "slope_bucket": "STEEP_60_75",
            "ice_condition": "SOLID_BLUE", "aspect": "S", "ice_thickness_cm": 26.0,
            "ice_surface_temp_c": -2.0, "slope_angle_deg": 72.0, "elevation_m": 3600.0,
            "candlestick_ratio": 0.2, "delamination_risk": 0.12, "ice_age_hours": 4.0,
            "solar_melt_windows": [],
        },
        {
            "pitch_id": "THICK-SUN", "name": "厚冰向阳", "crag_sector": "朝阳沟",
            "wi_grade": "WI4", "ice_style": "PURE_ICE", "slope_bucket": "STEEP_60_75",
            "ice_condition": "SOLID_BLUE", "aspect": "S", "ice_thickness_cm": 88.0,
            "ice_surface_temp_c": -9.0, "slope_angle_deg": 68.0, "elevation_m": 3600.0,
            "candlestick_ratio": 0.05, "delamination_risk": 0.05, "ice_age_hours": 8.0,
            "solar_melt_windows": [],
        },
        {
            "pitch_id": "NORTH-CTL", "name": "北坡对照", "crag_sector": "北壁",
            "wi_grade": "WI4", "ice_style": "PURE_ICE", "slope_bucket": "STEEP_60_75",
            "ice_condition": "SOLID_BLUE", "aspect": "N", "ice_thickness_cm": 45.0,
            "ice_surface_temp_c": -12.0, "slope_angle_deg": 70.0, "elevation_m": 3600.0,
            "candlestick_ratio": 0.05, "delamination_risk": 0.05, "ice_age_hours": 10.0,
            "solar_melt_windows": [],
        },
    ]


def _request() -> dict:
    return {
        "guide_id": "G-ENTRY", "max_wi_grade": "WI7", "style_preference": "ALPINE_ANY",
        "freezing_level_m": 4000.0, "climb_time_utc": "2026-01-18T02:00:00Z", "top_k": 10,
    }


class TestScheduleEntry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "schedule_entry.sqlite")
        self.pipe = IceClimbPipeline(vault_db_path=self.db)

    def tearDown(self) -> None:
        self.pipe.close()
        self.tmp.cleanup()

    def test_issue_melt_schedule_order_envelope(self) -> None:
        order = self.pipe.issue_melt_schedule(
            _request(), candidates=_candidates(), fit_custom_baseline=True
        )
        self.assertEqual(order.to_dict()["schedule_kind"], SCHEDULE_KIND)
        self.assertTrue(order.schedule_id.startswith("SCH-IRL-"))
        self.assertEqual(order.pitch_ids, [line["pitch_id"] for line in order.lines])
        doc = order.to_dict()
        self.assertEqual(doc["schedule_id"], order.schedule_id)
        self.assertIn("final_schedule", doc)
        self.assertIn("journal_entry", doc)
        self.assertEqual(doc["policy_version"], order.policy_version)
        # The adjudication story is visible on the issued sheet.
        by_id = {p["pitch_id"]: p for p in doc["final_schedule"]}
        self.assertEqual(by_id["THIN-SUN"]["adjudication_code"], "THIN_ICE_FULL_PENALTY")
        self.assertEqual(by_id["THICK-SUN"]["adjudication_code"], "THICK_ICE_RELIEVED_BY_RESERVE")

    def test_cli_schedule_and_closure_commands(self) -> None:
        tmp = Path(self.tmp.name)
        rank_input = tmp / "rank_input.json"
        rank_input.write_text(json.dumps({
            "guide_request": _request(),
            "candidates": _candidates(),
        }, ensure_ascii=False), encoding="utf-8")
        closure_file = tmp / "closures.json"
        closure_file.write_text(json.dumps([
            {"order_id": "CLI-CL-1", "scope_type": "PITCH", "targets": ["NORTH-CTL"],
             "issued_at_utc": "2026-01-18T01:00:00Z"},
        ], ensure_ascii=False), encoding="utf-8")

        code, out = run_cli([
            "--db", self.db, "schedule", "--input", str(rank_input),
            "--closure-file", str(closure_file),
        ])
        self.assertEqual(code, 0, out)
        self.assertIn("schedule_id", out)
        self.assertNotIn("NORTH-CTL", [p["pitch_id"] for p in out["final_schedule"]])
        self.assertIn("CLI-CL-1", out["closure_exclusions"][0]["matched_order_ids"])

        code_list, listed = run_cli(["--db", self.db, "closure", "list"])
        self.assertEqual(code_list, 0, listed)
        self.assertEqual(listed["snapshot"]["closure_version"], 1)
        self.assertTrue(listed["chain_verification"]["valid"])

        # The `run` alias shares the ranking entry.
        code_run, run_out = run_cli([
            "--db", self.db, "run", "--climber-grade", "WI7",
            "--preference", "ALPINE_ANY", "--freezing-level-m", "4000",
            "--climb-time-utc", "2026-01-18T02:00:00Z", "--top-k", "10",
            "--input", str(rank_input),
        ])
        self.assertEqual(code_run, 0, run_out)
        self.assertIn("final_schedule", run_out)

    def test_http_schedule_closure_and_release_routes(self) -> None:
        srv = create_server(host="127.0.0.1", port=0, db_path=str(Path(self.tmp.name) / "http_entry.sqlite"))
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            def call(method: str, path: str, body: dict | None = None):
                data = json.dumps(body).encode("utf-8") if body is not None else None
                req = urllib.request.Request(
                    base + path, data=data,
                    headers={"Content-Type": "application/json"}, method=method,
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            status, schedule = call("POST", "/api/v1/icefall/schedule", {
                "guide_request": _request(), "candidates": _candidates(),
            })
            self.assertEqual(status, 200)
            issued_ids = [p["pitch_id"] for p in schedule["final_schedule"]]
            self.assertIn("NORTH-CTL", issued_ids)

            status, receipt = call("POST", "/api/v1/icefall/closures", {
                "order_id": "HTTP-CL-1", "scope_type": "PITCH", "targets": ["NORTH-CTL"],
                "issued_at_utc": "2026-01-18T01:00:00Z",
            })
            self.assertEqual(status, 200)
            self.assertEqual(receipt["closure_version"], 1)

            status, listing = call("GET", "/api/v1/icefall/closures")
            self.assertEqual(status, 200)
            self.assertTrue(listing["chain_verification"]["valid"])

            status, released = call("POST", "/api/v1/icefall/schedule/release", {"schedule": schedule})
            self.assertEqual(status, 200)
            self.assertNotIn("NORTH-CTL", [p["pitch_id"] for p in released["final_schedule"]])
            self.assertEqual(released["release_enforcement"]["closed_pitch_ids"], ["NORTH-CTL"])

            status, bad = call("POST", "/api/v1/icefall/closures", {
                "order_id": "BAD", "scope_type": "NOPE", "targets": ["X"],
            })
            self.assertEqual(status, 400)
            self.assertEqual(bad["error_code"], "INVALID_CLOSURE_ORDER")
        finally:
            srv.shutdown()
            srv.pipeline.close()
            srv.server_close()


class TestHalfLifePinConsistency(unittest.TestCase):
    def test_explicit_policy_pin_does_not_read_shared_mutable_half_life(self) -> None:
        item = PitchRankItem(
            pitch_id="P-AGE12", wi_grade="WI4", ice_style="PURE_ICE",
            slope_bucket="STEEP_60_75", ice_condition="SOLID_BLUE", aspect="N",
            ice_age_hours=12.0, delamination_risk=0.05, solar_melt_windows=(),
            raw_logit=1.0, safety_prob=0.5, rank_index=1, valid=True,
        )
        svc = MeltAgeRerankService(
            policy=MeltRerankPolicy(freshness_half_life_hours=36.0), config_hash="shared-v1"
        )
        pinned = MeltRerankPolicy(freshness_half_life_hours=12.0, sun_thermal=SunThermalPolicy(enabled=False))
        result = svc.rerank(
            [item], "2026-01-18T02:00:00Z", use_cache=False,
            policy=pinned, config_hash="pinned-hash",
        )
        self.assertAlmostEqual(result.surviving_pitches[0].freshness_decay, 0.5, places=9)
        self.assertEqual(result.config_hash, "pinned-hash")
        # The shared service policy is untouched by the per-run pin.
        self.assertEqual(svc.policy.freshness_half_life_hours, 36.0)

    def test_concurrent_publish_and_rollback_never_mix_half_lives(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        pipe = IceClimbPipeline(vault_db_path=str(Path(tmp.name) / "conc.sqlite"))
        try:
            # Widen the rerank window so a publish can land inside an in-flight run.
            original_rerank = pipe.melt_rerank.rerank

            def slowed_rerank(*args, **kwargs):
                threading.Event().wait(0.003)
                return original_rerank(*args, **kwargs)

            pipe.melt_rerank.rerank = slowed_rerank  # type: ignore[method-assign]

            stop = threading.Event()
            publisher_errors: list[str] = []

            def publisher() -> None:
                toggle = [12.0, 36.0]
                step = 0
                while not stop.is_set():
                    try:
                        active = pipe.get_active_policy()
                        doc = active.policy.to_canonical_dict()
                        if step % 2 == 0:
                            doc["freshness_half_life_hours"] = toggle[step % 2]
                            pipe.publish_policy(
                                doc, expected_version=active.version,
                                published_by="conc-publisher", reason="hl-toggle",
                            )
                        else:
                            pipe.rollback_policy(
                                target_version=1, expected_version=active.version,
                                published_by="conc-publisher", reason="rb",
                            )
                        step += 1
                    except Exception as exc:  # optimistic-lock conflicts are expected
                        if type(exc).__name__ != "StalePolicyVersionError":
                            publisher_errors.append(repr(exc))
                    stop.wait(0.001)

            results: list[dict] = []
            rank_errors: list[str] = []

            def ranker() -> None:
                for _ in range(8):
                    try:
                        results.append(pipe.rank_pitches(
                            _request(), candidates=_candidates(), fit_custom_baseline=True
                        ))
                    except Exception as exc:  # pragma: no cover - failure surface
                        rank_errors.append(repr(exc))

            pub_thread = threading.Thread(target=publisher, daemon=True)
            pub_thread.start()
            rank_threads = [threading.Thread(target=ranker) for _ in range(6)]
            for thread in rank_threads:
                thread.start()
            for thread in rank_threads:
                thread.join()
            stop.set()
            pub_thread.join(timeout=5)

            self.assertEqual(rank_errors, [])
            self.assertEqual(publisher_errors, [])
            self.assertGreaterEqual(len(results), 48)

            version_half_life = {
                v.version: v.policy.freshness_half_life_hours
                for v in pipe.policy_vault.list_versions()
            }
            observed_half_lives = set()
            for result in results:
                meta = result["journal_entry"]["payload"]["metadata"]
                pinned_hl = meta["half_life_hours"]
                observed_half_lives.add(pinned_hl)
                # Hash/version identity is consistent across the whole run.
                self.assertEqual(result["config_hash"], result["melt_rerank"]["config_hash"])
                self.assertEqual(result["config_hash"], result["journal_entry"]["config_hash"])
                self.assertEqual(result["policy_version"], result["journal_entry"]["policy_version"])
                # The pinned half-life is exactly the one stored for that policy version.
                self.assertEqual(version_half_life[result["policy_version"]], pinned_hl)
                # Every decay line must match the single pinned half-life.
                for line in result["final_schedule"]:
                    expected_decay = math.pow(2.0, -line["ice_age_hours"] / pinned_hl)
                    self.assertAlmostEqual(line["freshness_decay"], expected_decay, places=6)

            # Both old (36h) and new (12h) half-lives were exercised by concurrent runs.
            self.assertEqual(observed_half_lives, {12.0, 36.0})
            self.assertTrue(pipe.verify_journal().valid)
        finally:
            pipe.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
