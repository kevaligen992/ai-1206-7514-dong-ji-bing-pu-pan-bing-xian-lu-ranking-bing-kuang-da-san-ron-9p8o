from __future__ import annotations

import json
import os
import tempfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .alpinist_ctx_prep import (
    AlpinistCtxPrepService,
    ClimberContext,
    ClimberContextInput,
    IcePitchSpec,
    PitchEligibilityDecision,
)
from .crag_policy_vault import CragPolicyVaultService, PolicyPublishReceipt, PolicyVersionSnapshot
from .crag_wal_store import CragWalStore
from .ice_ndcg_eval import EvalAggregateSummary, IceNdcgEvalService
from .icefall_closure import (
    IcefallClosureRegistry,
    REASON_CLOSURE_EXCLUDED,
)
from .icefall_rank_log import ChainVerificationReport, IcefallRankLogService
from .icefall_schedule import MeltScheduleOrder, build_melt_schedule_order, apply_closure_enforcement
from .icegrade_div_mix import DiversityPolicySpec, IceGradeDivMixService
from .icethick_welford_norm import (
    IceFeatureRecord,
    IceThickWelfordNormService,
    WelfordFeatureSnapshot,
)
from .melt_age_rerank import MeltAgeRerankService
from .pitch_safety_ranker import PitchSafetyInput, PitchSafetyRankerService


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class IceClimbPipeline:
    """End-to-end orchestrator wiring all 8 independent ice-climbing ranking subpackages."""

    def __init__(
        self,
        vault_db_path: str | Path | None = None,
        config_dir: str | Path | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        root = _default_project_root()
        self.config_dir = Path(config_dir or os.environ.get("ICE_CLIMB_CONFIG_DIR") or (root / "configs"))
        self.sample_dir = Path(sample_dir or os.environ.get("ICE_CLIMB_SAMPLE_DIR") or (root / "sample_data"))

        db_target = vault_db_path
        if db_target is None:
            db_target = os.environ.get("ICE_CLIMB_VAULT_DB") or ":memory:"
        self.store = CragWalStore(db_target)

        seed_policy = self._load_json_optional(self.config_dir / "crag_policy.json")
        seed_catalog = self._load_json_optional(self.config_dir / "icefall_pitches_seed.json")
        self.seed_pitches: list[dict[str, Any]] = list(
            (seed_catalog or {}).get("pitches", [])
        )

        self.ctx_prep = AlpinistCtxPrepService()
        self.welford_norm = IceThickWelfordNormService()
        self.safety_ranker = PitchSafetyRankerService()
        self.div_mix = IceGradeDivMixService()
        self.melt_rerank = MeltAgeRerankService()
        self.rank_log = IcefallRankLogService(store=self.store)
        self.closure_registry = IcefallClosureRegistry(store=self.store)
        self.policy_vault = CragPolicyVaultService(
            store=self.store,
            initial_policy=seed_policy,
            safety_ranker=self.safety_ranker,
            melt_reranker=self.melt_rerank,
            rank_logger=self.rank_log,
        )
        self.ndcg_eval = IceNdcgEvalService()
        self.baseline_snapshot: WelfordFeatureSnapshot | None = None
        if self.seed_pitches:
            self.baseline_snapshot = self._fit_welford_on_dicts(self.seed_pitches)

    def _load_json_optional(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def _to_feature_record(self, raw: dict[str, Any]) -> IceFeatureRecord:
        return IceFeatureRecord(
            pitch_id=str(raw["pitch_id"]),
            values={
                "ice_thickness_cm": float(raw.get("ice_thickness_cm", 45.0)),
                "ice_surface_temp_c": float(raw.get("ice_surface_temp_c", -8.0)),
                "slope_angle_deg": float(raw.get("slope_angle_deg", 70.0)),
                "elevation_m": float(raw.get("elevation_m", 3400.0)),
                "candlestick_ratio": float(raw.get("candlestick_ratio", 0.1)),
                "delamination_risk": float(raw.get("delamination_risk", 0.1)),
            },
        )

    def _fit_welford_on_dicts(self, pitches: Sequence[dict[str, Any]]) -> WelfordFeatureSnapshot:
        records = [self._to_feature_record(p) for p in pitches]
        return self.welford_norm.fit(records)

    def _build_safety_inputs(
        self,
        ctx: ClimberContext,
        raw_pitches: Sequence[dict[str, Any]],
        snapshot: WelfordFeatureSnapshot,
    ) -> tuple[list[PitchSafetyInput], list[PitchEligibilityDecision]]:
        safety_inputs: list[PitchSafetyInput] = []
        rejected: list[PitchEligibilityDecision] = []

        for raw in raw_pitches:
            spec = IcePitchSpec(
                pitch_id=str(raw["pitch_id"]),
                wi_grade=str(raw.get("wi_grade", "WI4")),
                ice_style=str(raw.get("ice_style", "PURE_ICE")),
                elevation_m=float(raw.get("elevation_m", 3400.0)),
                slope_bucket=str(raw.get("slope_bucket", "STEEP_60_75")),
                ice_condition=str(raw.get("ice_condition", "SOLID_BLUE")),
            )
            elig = self.ctx_prep.evaluate_pitch_eligibility(ctx, spec)
            if not elig.eligible:
                rejected.append(elig)
            norm = self.welford_norm.transform_one(self._to_feature_record(raw), frozen=snapshot)
            windows = tuple(dict(w) for w in raw.get("solar_melt_windows", []))
            safety_inputs.append(
                PitchSafetyInput(
                    pitch_id=spec.pitch_id,
                    wi_grade=spec.wi_grade,
                    ice_style=spec.ice_style,
                    slope_bucket=spec.slope_bucket,
                    ice_condition=spec.ice_condition,
                    aspect=str(raw.get("aspect", "N")).upper(),
                    ice_age_hours=float(raw.get("ice_age_hours", 12.0)),
                    candlestick_ratio=float(raw.get("candlestick_ratio", 0.1)),
                    delamination_risk=float(raw.get("delamination_risk", 0.1)),
                    solar_melt_windows=windows,
                    normalized_features=norm,
                    eligibility=elig,
                    valid=elig.eligible,
                    crag_sector=str(raw.get("crag_sector", "")),
                    elevation_m=float(raw.get("elevation_m", 3400.0)),
                    ice_thickness_cm=float(raw.get("ice_thickness_cm", 45.0)),
                )
            )
        return safety_inputs, rejected

    def rank_pitches(
        self,
        guide_request: dict[str, Any],
        candidates: Sequence[dict[str, Any]] | None = None,
        top_k_override: int | None = None,
        fit_custom_baseline: bool = False,
        closure_orders: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        # Pin the exact policy version/config snapshot for this whole run.  A
        # concurrent publish/rollback may swap the shared downstream services'
        # mutable policy/hash, but this run keeps using the pinned half-life and
        # weights end-to-end (no old/new half-life mixing).
        active = self.policy_vault.get_active_policy()
        policy = active.policy
        pinned_melt_policy = self.policy_vault.build_melt_rerank_policy(policy)
        pinned_safety_weights = replace(
            self.safety_ranker.weights, temperature=float(policy.temperature)
        )

        raw_pitches = list(candidates) if candidates is not None else list(self.seed_pitches)
        if not raw_pitches:
            raise ValueError("Candidate pitch list cannot be empty")

        req_top_k = top_k_override if top_k_override is not None else int(guide_request.get("top_k", policy.top_k))
        ctx_in = ClimberContextInput(
            guide_id=str(guide_request.get("guide_id", "GUIDE-ANON")),
            max_wi_grade=guide_request["max_wi_grade"],
            style_preference=str(guide_request.get("style_preference", "PURE_ICE")),
            freezing_level_m=float(guide_request["freezing_level_m"]),
            climb_time_utc=str(guide_request["climb_time_utc"]),
            top_k=req_top_k,
            allow_over_grade_steps=int(
                guide_request.get("allow_over_grade_steps", policy.allow_over_grade_steps)
            ),
            freezing_margin_m=float(
                guide_request.get("freezing_margin_m", policy.freezing_margin_m)
            ),
        )
        ctx = self.ctx_prep.prepare_context(ctx_in)
        issued_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        # Closure orders supplied with the request are recorded only after the
        # request is validated; the run then pins its closure snapshot.  The
        # registry is append-only/monotonic: a late record only grows the
        # enforced closure set.
        inline_orders: list[dict[str, Any]] = list(closure_orders or [])
        request_orders = guide_request.get("closure_orders")
        if isinstance(request_orders, list):
            inline_orders.extend(o for o in request_orders if isinstance(o, dict))
        for order in inline_orders:
            self.closure_registry.register_order(order)

        closure_snapshot = self.closure_registry.snapshot()
        closure_report = self.closure_registry.enforce(raw_pitches, closure_snapshot)
        closed_ids = set(closure_report.closed_pitch_ids)
        working_pitches = [
            pitch for pitch in raw_pitches
            if str(pitch.get("pitch_id")) not in closed_ids
        ]
        closure_exclusions = [
            {
                **decision.to_dict(),
                "reason_code": REASON_CLOSURE_EXCLUDED,
                "enforcement_stage": "PRE_RANK_REGISTRY",
            }
            for decision in closure_report.decisions
            if decision.closed
        ]

        if not working_pitches:
            # Every candidate is blocked by a current closure order: issue an
            # explicit empty schedule rather than feeding an empty batch into
            # the Welford fitter (whose EMPTY_FIT_BATCH contract is intentional).
            schedule_status = "ALL_CLOSED_BY_CLOSURE_ORDER"
            journal_entry = self.rank_log.append_decision(
                guide_id=ctx.guide_id,
                policy_version=active.version,
                config_hash=active.config_hash,
                top_pitch_ids=[],
                excluded_pitch_ids=sorted(closed_ids),
                metadata={
                    "status_code": schedule_status,
                    "schedule_status": schedule_status,
                    "conserved_count": 0,
                    "rejected_eligibility": 0,
                    "half_life_hours": pinned_melt_policy.freshness_half_life_hours,
                    "policy_version_pin": active.version,
                    "closure_version": closure_snapshot.closure_version,
                    "closure_hash": closure_snapshot.closure_hash,
                    "closure_excluded_ids": sorted(closed_ids),
                    "sun_adjudicated_ids": [],
                },
            )
            return {
                "schedule_id": f"SCH-{journal_entry.entry_id}",
                "issued_at_utc": issued_at,
                "schedule_status": schedule_status,
                "policy_version": active.version,
                "config_hash": active.config_hash,
                "degraded": active.degraded,
                "fallback_reason": active.fallback_reason,
                "guide_context": ctx.to_dict(),
                "welford_zero_variance_features": [],
                "eligibility_rejected": [],
                "safety_ranking": {
                    "guide_id": ctx.guide_id,
                    "config_hash": active.config_hash,
                    "logsumexp_z": None,
                    "all_masked": True,
                    "status_code": "ALL_MASKED_QUEUE",
                    "cache_hit": False,
                    "ranked_items": [],
                    "climber_warnings": list(ctx.warnings),
                },
                "diversity_scatter": {
                    "target_k": ctx.top_k,
                    "conserved_count": 0,
                    "slope_quotas": [],
                    "condition_quotas": [],
                    "scattered_items": [],
                    "consecutive_slope_repeats": 0,
                    "consecutive_condition_repeats": 0,
                },
                "melt_rerank": {
                    "climb_time_utc": ctx.climb_time_utc.isoformat().replace("+00:00", "Z"),
                    "config_hash": active.config_hash,
                    "cache_hit": False,
                    "status_code": schedule_status,
                    "surviving_pitches": [],
                    "excluded_pitches": [],
                    "sun_adjudication": None,
                },
                "sun_adjudication": None,
                "closure": closure_snapshot.to_dict(),
                "closure_exclusions": closure_exclusions,
                "final_schedule": [],
                "journal_entry": journal_entry.to_dict(),
            }

        if fit_custom_baseline or self.baseline_snapshot is None:
            snapshot = self._fit_welford_on_dicts(working_pitches)
        else:
            snapshot = self.baseline_snapshot

        safety_inputs, rejected_elig = self._build_safety_inputs(ctx, working_pitches, snapshot)
        safety_res = self.safety_ranker.rank_queue(
            ctx,
            safety_inputs,
            config_hash=active.config_hash,
            weights=pinned_safety_weights,
        )

        div_policy = DiversityPolicySpec(
            top_k=ctx.top_k,
            window_size=policy.window_size,
            max_per_bucket_in_window=policy.max_per_bucket_in_window,
            max_consecutive_same_grade=policy.max_consecutive_same_grade,
            slope_bucket_weights=policy.slope_bucket_weights,
            condition_bucket_weights=policy.condition_bucket_weights,
        )
        div_res = self.div_mix.diversify(safety_res.ranked_items, policy=div_policy)
        melt_res = self.melt_rerank.rerank(
            div_res.scattered_items,
            climb_time_utc=ctx.climb_time_utc,
            policy=pinned_melt_policy,
            config_hash=active.config_hash,
            freezing_level_m=float(ctx.freezing_level_m),
        )

        top_ids = [p.pitch_id for p in melt_res.surviving_pitches]
        excluded_ids = [e.pitch_id for e in melt_res.excluded_pitches]
        for closed_id in sorted(closed_ids):
            if closed_id not in excluded_ids:
                excluded_ids.append(closed_id)

        schedule_status = melt_res.status_code
        journal_entry = self.rank_log.append_decision(
            guide_id=ctx.guide_id,
            policy_version=active.version,
            config_hash=active.config_hash,
            top_pitch_ids=top_ids,
            excluded_pitch_ids=excluded_ids,
            metadata={
                "status_code": melt_res.status_code,
                "schedule_status": schedule_status,
                "conserved_count": div_res.conserved_count,
                "rejected_eligibility": len(rejected_elig),
                "half_life_hours": pinned_melt_policy.freshness_half_life_hours,
                "policy_version_pin": active.version,
                "closure_version": closure_snapshot.closure_version,
                "closure_hash": closure_snapshot.closure_hash,
                "closure_excluded_ids": sorted(closed_ids),
                "sun_adjudicated_ids": (
                    list(melt_res.adjudication_report.adjudicated_pitch_ids)
                    if melt_res.adjudication_report is not None
                    else []
                ),
            },
        )
        schedule_id = f"SCH-{journal_entry.entry_id}"
        return {
            "schedule_id": schedule_id,
            "issued_at_utc": issued_at,
            "schedule_status": schedule_status,
            "policy_version": active.version,
            "config_hash": active.config_hash,
            "degraded": active.degraded,
            "fallback_reason": active.fallback_reason,
            "guide_context": ctx.to_dict(),
            "welford_zero_variance_features": list(snapshot.zero_variance_features),
            "eligibility_rejected": [r.to_dict() for r in rejected_elig],
            "safety_ranking": safety_res.to_dict(),
            "diversity_scatter": div_res.to_dict(),
            "melt_rerank": melt_res.to_dict(),
            "sun_adjudication": (
                melt_res.adjudication_report.to_dict()
                if melt_res.adjudication_report is not None
                else None
            ),
            "closure": closure_snapshot.to_dict(),
            "closure_exclusions": closure_exclusions,
            "final_schedule": [p.to_dict() for p in melt_res.surviving_pitches],
            "journal_entry": journal_entry.to_dict(),
        }

    def issue_melt_schedule(
        self,
        guide_request: dict[str, Any],
        candidates: Sequence[dict[str, Any]] | None = None,
        top_k_override: int | None = None,
        fit_custom_baseline: bool = False,
        closure_orders: Sequence[dict[str, Any]] | None = None,
    ) -> MeltScheduleOrder:
        """Icefall scheduling entry: issue the melt-timeliness ranking order."""
        result = self.rank_pitches(
            guide_request,
            candidates=candidates,
            top_k_override=top_k_override,
            fit_custom_baseline=fit_custom_baseline,
            closure_orders=closure_orders,
        )
        return build_melt_schedule_order(result)

    def register_closure_order(self, order: dict[str, Any]) -> Any:
        """Record an icefall closure order (append-only, idempotent on order_id)."""
        return self.closure_registry.register_order(order)

    def list_closure_orders(self) -> list[Any]:
        return self.closure_registry.list_orders()

    def closure_snapshot(self) -> Any:
        return self.closure_registry.snapshot()

    def release_issued_schedule(
        self, schedule: dict[str, Any] | MeltScheduleOrder
    ) -> dict[str, Any]:
        """Re-release an already-issued schedule against the CURRENT closure set.

        Closure orders arriving after issuance must never let a closed segment
        pass again.  Historical journal entries and the original result object
        are not mutated; the returned document carries an audit enforcement
        block and renumbered lines.
        """
        if isinstance(schedule, MeltScheduleOrder):
            result = schedule.to_dict()
        else:
            result = dict(schedule)
        snapshot = self.closure_registry.snapshot()
        report = self.closure_registry.enforce(result.get("final_schedule", []), snapshot)
        return apply_closure_enforcement(result, report)

    # Descriptive alias for the post-issuance closure enforcement entry.
    enforce_issued_schedule = release_issued_schedule

    # Entry-point aliases for the icefall scheduling (排单) surface.
    issue_schedule = issue_melt_schedule
    run_schedule = issue_melt_schedule
    create_melt_schedule = issue_melt_schedule

    # Closure registry convenience aliases.
    register_closure = register_closure_order
    list_closures = list_closure_orders
    closure_snapshot_view = closure_snapshot

    def run_demo(self) -> dict[str, Any]:
        req_file = self.sample_dir / "guide_climb_requests.json"
        requests_data = self._load_json_optional(req_file) or {"requests": []}
        valid_results: list[dict[str, Any]] = []
        rejected_requests: list[dict[str, Any]] = []

        for req in requests_data.get("requests", []):
            try:
                valid_results.append(self.rank_pitches(req))
            except Exception as exc:
                rejected_requests.append(
                    {
                        "guide_id": req.get("guide_id"),
                        "error_code": getattr(exc, "code", type(exc).__name__),
                        "error": str(exc),
                    }
                )
        return {
            "mode": "demo",
            "active_policy": self.policy_vault.get_active_policy().to_dict(),
            "ranked_runs": valid_results,
            "rejected_requests": rejected_requests,
            "journal_verification": self.rank_log.verify_chain().to_dict(),
        }

    def run_degraded_scenarios(self) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="ice_climb_degraded_") as tmp_dir:
            blocker_file = Path(tmp_dir) / "blocker_file"
            blocker_file.write_text("regular file blocking sqlite directory", encoding="utf-8")
            blocked_db = blocker_file / "nested.sqlite"
            degraded_pipe = IceClimbPipeline(
                vault_db_path=blocked_db,
                config_dir=self.config_dir,
                sample_dir=self.sample_dir,
            )
            dirty_data = self._load_json_optional(self.sample_dir / "icefall_candidates_dirty.json") or {}
            dirty_pitches = list(dirty_data.get("telemetry_offset_batch", []))
            dirty_req = {
                "guide_id": "GUIDE-DEGRADED-PROBE",
                "max_wi_grade": "WI5",
                "style_preference": "ALPINE_ANY",
                "freezing_level_m": 4000.0,
                "climb_time_utc": "2026-01-18T06:30:00Z",
                "top_k": 4,
            }
            dirty_rank = degraded_pipe.rank_pitches(
                dirty_req, candidates=dirty_pitches, fit_custom_baseline=True
            )
            export_res = degraded_pipe.rank_log.export_snapshot(blocker_file / "nested_journal.json")
            eval_summary = degraded_pipe.run_eval()
            return {
                "mode": "degraded",
                "store_status": {
                    "degraded": degraded_pipe.store.status.degraded,
                    "fallback_reason": degraded_pipe.store.status.fallback_reason,
                    "journal_mode": degraded_pipe.store.status.journal_mode,
                },
                "dirty_telemetry_run": {
                    "zero_variance_features": dirty_rank["welford_zero_variance_features"],
                    "excluded_melt_count": len(dirty_rank["melt_rerank"]["excluded_pitches"]),
                    "surviving_count": len(dirty_rank["final_schedule"]),
                    "final_schedule": dirty_rank["final_schedule"],
                },
                "blocked_export_result": export_res.to_dict(),
                "eval_degenerate_slices": eval_summary.to_dict(),
            }

    def run_eval(
        self, eval_payload: dict[str, Any] | None = None, k_override: int | None = None
    ) -> EvalAggregateSummary:
        data = eval_payload
        if data is None:
            data = self._load_json_optional(self.sample_dir / "ice_eval_queries.json") or {
                "k": 4,
                "queries": [],
            }
        k = k_override if k_override is not None else int(data.get("k", 4))
        return self.ndcg_eval.evaluate_suite(data.get("queries", []), k=k)

    def get_active_policy(self) -> PolicyVersionSnapshot:
        return self.policy_vault.get_active_policy()

    def publish_policy(
        self, payload: dict[str, Any], expected_version: int, published_by: str, reason: str
    ) -> PolicyPublishReceipt:
        return self.policy_vault.publish_policy(
            new_policy=payload,
            expected_version=expected_version,
            published_by=published_by,
            reason=reason,
        )

    def rollback_policy(
        self, target_version: int, expected_version: int, published_by: str, reason: str
    ) -> PolicyPublishReceipt:
        return self.policy_vault.rollback_to_version(
            target_version=target_version,
            expected_version=expected_version,
            published_by=published_by,
            reason=reason,
        )

    def verify_journal(self) -> ChainVerificationReport:
        return self.rank_log.verify_chain()

    def close(self) -> None:
        self.store.close()
