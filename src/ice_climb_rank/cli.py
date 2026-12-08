from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .pipeline import IceClimbPipeline


def _add_rank_arguments(p: argparse.ArgumentParser, *, guide_default: str) -> None:
    p.add_argument("--guide-id", default=guide_default)
    p.add_argument("--climber-grade", default="WI5")
    p.add_argument("--preference", default="PURE_ICE")
    p.add_argument("--freezing-level-m", type=float, default=3800.0)
    p.add_argument("--climb-time-utc", default="2026-01-18T06:45:00Z")
    p.add_argument("--top-k", type=int, default=6)
    p.add_argument("--input", default=None, help="Optional JSON file with guide_request and candidates")
    p.add_argument("--closure-file", default=None, help="Optional JSON file with closure order(s)")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ice_climb_rank.cli",
        description="Icefall climbing route ranker, slope/condition scatterer, and melt-window reranker",
    )
    parser.add_argument("--db", default=None, help="Optional SQLite WAL vault path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run end-to-end sample ranking workflow")
    sub.add_parser("degraded", help="Run degraded storage, zero-variance telemetry, and empty-set eval")

    rerank_p = sub.add_parser("rerank", help="Rank icefall pitches for a guide request")
    _add_rank_arguments(rerank_p, guide_default="GUIDE-CLI-01")

    schedule_p = sub.add_parser("schedule", help="Issue the melt-timeliness ranking order (icefall scheduling entry)")
    _add_rank_arguments(schedule_p, guide_default="GUIDE-CLI-SCHEDULE")

    run_p = sub.add_parser("run", help="Alias for the rerank/schedule ranking entry")
    _add_rank_arguments(run_p, guide_default="GUIDE-CLI-RUN")

    policy_p = sub.add_parser("policy", help="Inspect, publish, or rollback crag policy versions")
    policy_p.add_argument("action", choices=["show", "publish", "rollback"])
    policy_p.add_argument("--expected-version", type=int, default=1)
    policy_p.add_argument("--target-version", type=int, default=1)
    policy_p.add_argument("--policy-file", default=None)
    policy_p.add_argument("--top-k", type=int, default=None)
    policy_p.add_argument("--half-life-hours", type=float, default=None)
    policy_p.add_argument("--actor", default="cli-guide")
    policy_p.add_argument("--reason", default="cli_policy_change")

    closure_p = sub.add_parser("closure", help="Register or list icefall closure orders (冰瀑封闭令)")
    closure_p.add_argument("action", choices=["register", "list", "verify"])
    closure_p.add_argument("--order-file", default=None, help="JSON file containing one closure order object")
    closure_p.add_argument("--order-json", default=None, help="Inline JSON closure order object")

    eval_p = sub.add_parser("eval", help="Evaluate offline NDCG@k, MRR, and Recall@k")
    eval_p.add_argument("--eval-file", default=None, help="Optional JSON file with eval queries")
    eval_p.add_argument("--k", type=int, default=None)
    return parser


def _load_closure_orders(path: str | None) -> list[dict[str, Any]]:
    if not path:
        return []
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(payload, list):
        return [dict(o) for o in payload if isinstance(o, dict)]
    if isinstance(payload, dict):
        for key in ("closure_orders", "orders"):
            if isinstance(payload.get(key), list):
                return [dict(o) for o in payload[key] if isinstance(o, dict)]
        if payload.get("order_id") or payload.get("scope_type"):
            return [dict(payload)]
    return []


def _build_rank_inputs(args: argparse.Namespace) -> tuple[dict[str, Any], list[dict[str, Any]] | None, bool, list[dict[str, Any]]]:
    candidates: list[dict[str, Any]] | None = None
    fit_custom = False
    guide_req: dict[str, Any] = {
        "guide_id": args.guide_id,
        "max_wi_grade": args.climber_grade,
        "style_preference": args.preference,
        "freezing_level_m": args.freezing_level_m,
        "climb_time_utc": args.climb_time_utc,
        "top_k": args.top_k,
    }
    closure_orders = _load_closure_orders(getattr(args, "closure_file", None))
    if args.input:
        payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
        if "guide_request" in payload:
            guide_req.update(payload["guide_request"])
        if "candidates" in payload:
            candidates = list(payload["candidates"])
            fit_custom = True
        if isinstance(payload.get("closure_orders"), list):
            closure_orders.extend(dict(o) for o in payload["closure_orders"] if isinstance(o, dict))
    return guide_req, candidates, fit_custom, closure_orders


def _handle_rerank(pipe: IceClimbPipeline, args: argparse.Namespace) -> dict[str, Any]:
    guide_req, candidates, fit_custom, closure_orders = _build_rank_inputs(args)
    return pipe.rank_pitches(
        guide_req,
        candidates=candidates,
        fit_custom_baseline=fit_custom,
        closure_orders=closure_orders,
    )


def _handle_schedule(pipe: IceClimbPipeline, args: argparse.Namespace) -> dict[str, Any]:
    guide_req, candidates, fit_custom, closure_orders = _build_rank_inputs(args)
    order = pipe.issue_melt_schedule(
        guide_req,
        candidates=candidates,
        fit_custom_baseline=fit_custom,
        closure_orders=closure_orders,
    )
    return order.to_dict()


def _handle_closure(pipe: IceClimbPipeline, args: argparse.Namespace) -> dict[str, Any]:
    if args.action == "list":
        snapshot = pipe.closure_snapshot()
        return {
            "closures": [o.to_dict() for o in pipe.list_closure_orders()],
            "snapshot": snapshot.to_dict(),
            "chain_verification": pipe.closure_registry.verify_chain(),
        }
    if args.action == "verify":
        return {"chain_verification": pipe.closure_registry.verify_chain()}

    if args.order_json:
        order = json.loads(args.order_json)
    elif args.order_file:
        order = json.loads(Path(args.order_file).read_text(encoding="utf-8"))
    else:
        return {"error_code": "INVALID_CLOSURE_ORDER", "error": "closure register requires --order-file or --order-json"}
    if isinstance(order, list):
        receipts = [pipe.register_closure_order(o).to_dict() for o in order]
        return {"receipts": receipts, "count": len(receipts)}
    receipt = pipe.register_closure_order(order)
    return receipt.to_dict()


def _handle_policy(pipe: IceClimbPipeline, args: argparse.Namespace) -> dict[str, Any]:
    if args.action == "show":
        return {
            "active": pipe.get_active_policy().to_dict(),
            "versions": [v.to_dict() for v in pipe.policy_vault.list_versions()],
        }
    if args.action == "publish":
        active_dict = pipe.get_active_policy().policy.to_canonical_dict()
        if args.policy_file:
            active_dict.update(json.loads(Path(args.policy_file).read_text(encoding="utf-8")))
        if args.top_k is not None:
            active_dict["top_k"] = args.top_k
        if args.half_life_hours is not None:
            active_dict["freshness_half_life_hours"] = args.half_life_hours
        receipt = pipe.publish_policy(
            payload=active_dict,
            expected_version=args.expected_version,
            published_by=args.actor,
            reason=args.reason,
        )
        return receipt.to_dict()
    receipt = pipe.rollback_policy(
        target_version=args.target_version,
        expected_version=args.expected_version,
        published_by=args.actor,
        reason=args.reason,
    )
    return receipt.to_dict()


def _handle_eval(pipe: IceClimbPipeline, args: argparse.Namespace) -> dict[str, Any]:
    payload = None
    if args.eval_file:
        payload = json.loads(Path(args.eval_file).read_text(encoding="utf-8"))
    summary = pipe.run_eval(eval_payload=payload, k_override=args.k)
    return summary.to_dict()


def run_cli(argv: Sequence[str] | None = None) -> tuple[int, dict[str, Any]]:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    pipe = IceClimbPipeline(vault_db_path=args.db)
    try:
        if args.command == "demo":
            return 0, pipe.run_demo()
        if args.command == "degraded":
            return 0, pipe.run_degraded_scenarios()
        if args.command in ("rerank", "run"):
            return 0, _handle_rerank(pipe, args)
        if args.command == "schedule":
            return 0, _handle_schedule(pipe, args)
        if args.command == "closure":
            return 0, _handle_closure(pipe, args)
        if args.command == "policy":
            return 0, _handle_policy(pipe, args)
        if args.command == "eval":
            return 0, _handle_eval(pipe, args)
        return 2, {"error_code": "UNKNOWN_COMMAND", "error": f"Unknown command {args.command}"}
    except Exception as exc:
        return 1, {
            "error_code": getattr(exc, "code", type(exc).__name__),
            "error": str(exc),
        }
    finally:
        pipe.close()


def main(argv: Sequence[str] | None = None) -> int:
    code, payload = run_cli(argv)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
