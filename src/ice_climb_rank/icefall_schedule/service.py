"""Builds melt-timeliness schedule orders and enforces late closure orders."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any

from ..icefall_closure.contracts import ClosureEnforcementReport, REASON_CLOSURE_EXCLUDED
from .contracts import MeltScheduleOrder


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def build_melt_schedule_order(result: dict[str, Any]) -> MeltScheduleOrder:
    """Wrap a ``IceClimbPipeline.rank_pitches`` result into an issued order."""
    journal = result.get("journal_entry") or {}
    schedule_id = str(result.get("schedule_id") or f"SCH-{journal.get('entry_id', 'LOCAL')}")
    melt = result.get("melt_rerank") or {}
    closure = result.get("closure") or {}
    lines = tuple(dict(p) for p in result.get("final_schedule", []))
    melt_excluded = tuple(dict(e) for e in melt.get("excluded_pitches", []))
    closure_excluded = tuple(dict(e) for e in result.get("closure_exclusions", []))
    sections = {
        key: result[key]
        for key in (
            "degraded",
            "fallback_reason",
            "guide_context",
            "welford_zero_variance_features",
            "eligibility_rejected",
            "safety_ranking",
            "diversity_scatter",
            "melt_rerank",
            "closure",
            "sun_adjudication",
        )
        if key in result
    }
    return MeltScheduleOrder(
        schedule_id=schedule_id,
        guide_id=str((result.get("guide_context") or {}).get("guide_id", "GUIDE-ANON")),
        issued_at_utc=str(result.get("issued_at_utc") or _now_iso()),
        status_code=str(result.get("schedule_status") or melt.get("status_code") or "OK"),
        policy_version=int(result.get("policy_version", journal.get("policy_version", 0))),
        config_hash=str(result.get("config_hash", journal.get("config_hash", ""))),
        closure_version=int(closure.get("closure_version", 0)),
        closure_hash=str(closure.get("closure_hash", "0" * 64)),
        climb_time_utc=str((result.get("guide_context") or {}).get("climb_time_utc")
                           or melt.get("climb_time_utc", "")),
        freezing_level_m=float((result.get("guide_context") or {}).get("freezing_level_m", 0.0)),
        lines=lines,
        melt_excluded=melt_excluded,
        closure_excluded=closure_excluded,
        sun_adjudication=result.get("sun_adjudication"),
        journal_entry=dict(journal),
        sections=sections,
        release_enforcement=result.get("release_enforcement"),
    )


def apply_closure_enforcement(
    result: dict[str, Any],
    report: ClosureEnforcementReport,
    *,
    enforced_at_utc: str | None = None,
) -> dict[str, Any]:
    """Strip currently-closed pitches from an already-issued ranking result.

    The input is never mutated; historical journal entries stay untouched.  The
    returned document is the re-released schedule with closed lines removed and
    ranks renumbered, plus a ``release_enforcement`` audit block.
    """
    updated = copy.deepcopy(result)
    closed_ids = set(report.closed_pitch_ids)
    enforcement_decisions = [
        d.to_dict() for d in report.decisions if d.closed
    ]

    new_lines: list[dict[str, Any]] = []
    for line in updated.get("final_schedule", []):
        if str(line.get("pitch_id")) in closed_ids:
            continue
        new_lines.append(dict(line))
    for rank, line in enumerate(new_lines, start=1):
        line["final_rank"] = rank
    updated["final_schedule"] = new_lines

    melt = updated.get("melt_rerank")
    if isinstance(melt, dict):
        survivors = [
            dict(p) for p in melt.get("surviving_pitches", [])
            if str(p.get("pitch_id")) not in closed_ids
        ]
        for rank, pitch in enumerate(survivors, start=1):
            pitch["final_rank"] = rank
        melt["surviving_pitches"] = survivors
        melt["status_code"] = "ALL_CLOSED_BY_CLOSURE_ORDER" if not survivors else melt.get("status_code", "OK")

    closure_exclusions = list(updated.get("closure_exclusions", []))
    existing_closed = {str(e.get("pitch_id")) for e in closure_exclusions}
    for decision in enforcement_decisions:
        pid = decision["pitch_id"]
        if pid in existing_closed:
            continue
        closure_exclusions.append({
            "pitch_id": pid,
            "reason_code": REASON_CLOSURE_EXCLUDED,
            "matched_order_ids": decision["matched_order_ids"],
            "scope_types": decision["scope_types"],
            "enforcement_stage": "POST_ISSUE_RELEASE",
        })
    updated["closure_exclusions"] = closure_exclusions

    enforcement = report.to_dict()
    enforcement["enforced_at_utc"] = enforced_at_utc or _now_iso()
    enforcement["stage"] = "POST_ISSUE_RELEASE"
    updated["release_enforcement"] = enforcement
    if not new_lines:
        updated["schedule_status"] = "ALL_CLOSED_BY_CLOSURE_ORDER"
    else:
        updated["schedule_status"] = str(updated.get("schedule_status") or "OK")
    return updated
