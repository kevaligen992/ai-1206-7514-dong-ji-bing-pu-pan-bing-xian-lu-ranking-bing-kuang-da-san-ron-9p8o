"""Append-only icefall closure-order registry with scope adjudication."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Sequence

from ..crag_wal_store import CragWalStore
from ..sun_melt_adjudication.service import normalize_aspect as _normalize_aspect
from .contracts import (
    CLOSURE_STATUS_ACTIVE,
    CLOSURE_SCOPES,
    REASON_CLOSURE_EXCLUDED,
    ClosureEnforcementReport,
    ClosureOrder,
    ClosureOrderError,
    ClosurePitchDecision,
    ClosureReceipt,
    ClosureSnapshot,
    SCOPE_ALL,
    SCOPE_ASPECT,
    SCOPE_PITCH,
    SCOPE_SECTOR,
)

CLOSURE_GENESIS_HASH: str = "0" * 64


def parse_closure_timestamp(raw: str | datetime | None, *, default_now: bool = False) -> datetime:
    if raw is None or raw == "":
        if default_now:
            return datetime.now(timezone.utc)
        raise ClosureOrderError("INVALID_CLOSURE_ORDER", "closure order timestamp is required")
    if isinstance(raw, datetime):
        dt = raw
    else:
        text = str(raw).strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ClosureOrderError(
                "INVALID_CLOSURE_ORDER", f"Malformed closure timestamp: {raw!r}"
            ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def compute_closure_order_hash(
    seq_no: int,
    order_id: str,
    scope_type: str,
    targets: Sequence[str],
    issued_at_utc: str,
    received_at_utc: str,
    issued_by: str,
    reason: str,
    prev_hash: str,
) -> str:
    canonical = json.dumps(
        {
            "seq_no": seq_no,
            "order_id": order_id,
            "scope_type": scope_type,
            "targets": list(targets),
            "issued_at_utc": issued_at_utc,
            "received_at_utc": received_at_utc,
            "issued_by": issued_by,
            "reason": reason,
            "prev_hash": prev_hash,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _field(item: Any, name: str) -> Any:
    if isinstance(item, dict):
        return item.get(name)
    return getattr(item, name, None)


def normalize_aspect_code(raw_aspect: Any) -> str:
    """Normalize an aspect token, accepting codes, English names, and Chinese."""
    return _normalize_aspect(raw_aspect)


class IcefallClosureRegistry:
    """Thread-safe, monotonic closure ledger backed by the shared WAL store."""

    def __init__(self, store: CragWalStore | None = None) -> None:
        self._store = store or CragWalStore(":memory:")

    @property
    def store(self) -> CragWalStore:
        return self._store

    def _row_to_order(self, row: dict[str, Any]) -> ClosureOrder:
        return ClosureOrder(
            seq_no=int(row["seq_no"]),
            order_id=str(row["order_id"]),
            scope_type=str(row["scope_type"]),
            targets=tuple(json.loads(str(row["targets_json"]))),
            issued_at_utc=str(row["issued_at_utc"]),
            received_at_utc=str(row["received_at_utc"]),
            issued_by=str(row["issued_by"]),
            reason=str(row["reason"]),
            status=str(row["status"]),
            order_hash=str(row["order_hash"]),
        )

    def list_orders(self) -> list[ClosureOrder]:
        rows = self._store.fetch_all(
            "SELECT * FROM icefall_closure_orders ORDER BY seq_no ASC"
        )
        return [self._row_to_order(r) for r in rows]

    def get_order(self, order_id: str) -> ClosureOrder | None:
        row = self._store.fetch_one(
            "SELECT * FROM icefall_closure_orders WHERE order_id = ?", (str(order_id),)
        )
        return self._row_to_order(row) if row is not None else None

    def snapshot(self) -> ClosureSnapshot:
        orders = tuple(self.list_orders())
        version = int(orders[-1].seq_no) if orders else 0
        head_hash = orders[-1].order_hash if orders else CLOSURE_GENESIS_HASH
        return ClosureSnapshot(closure_version=version, closure_hash=head_hash, orders=orders)

    def verify_chain(self) -> dict[str, Any]:
        """Recompute the closure hash chain; returns a verification report."""
        orders = self.list_orders()
        prev = CLOSURE_GENESIS_HASH
        for expected_seq, order in enumerate(orders, start=1):
            recomputed = compute_closure_order_hash(
                seq_no=order.seq_no,
                order_id=order.order_id,
                scope_type=order.scope_type,
                targets=order.targets,
                issued_at_utc=order.issued_at_utc,
                received_at_utc=order.received_at_utc,
                issued_by=order.issued_by,
                reason=order.reason,
                prev_hash=prev,
            )
            if order.seq_no != expected_seq or order.order_hash != recomputed:
                return {
                    "valid": False,
                    "total_orders": len(orders),
                    "broken_seq": order.seq_no,
                    "reason_code": "CLOSURE_CHAIN_BROKEN",
                    "head_hash": prev,
                }
            prev = order.order_hash
        return {
            "valid": True,
            "total_orders": len(orders),
            "broken_seq": None,
            "reason_code": "OK" if orders else "EMPTY_CLOSURE_CHAIN",
            "head_hash": prev,
        }

    def register_order(
        self,
        order: dict[str, Any] | ClosureOrder,
        *,
        now_utc: datetime | None = None,
    ) -> ClosureReceipt:
        """Append a closure order.

        Registration is idempotent on ``order_id`` and strictly append-only: a
        late record (old ``issued_at_utc``) is still recorded and enforced but
        never removes or rewrites prior orders/schedule results.
        """
        if isinstance(order, ClosureOrder):
            raw: dict[str, Any] = order.to_dict()
        else:
            raw = dict(order)

        order_id = str(raw.get("order_id") or "").strip()
        if not order_id:
            raise ClosureOrderError("INVALID_CLOSURE_ORDER", "order_id must be non-empty")
        scope_type = str(raw.get("scope_type") or SCOPE_PITCH).strip().upper()
        if scope_type not in CLOSURE_SCOPES:
            raise ClosureOrderError(
                "INVALID_CLOSURE_ORDER",
                f"scope_type must be one of {CLOSURE_SCOPES}, got {scope_type!r}",
            )

        raw_targets = raw.get("targets", raw.get("pitch_ids", ()))
        if isinstance(raw_targets, str):
            targets = tuple(t.strip() for t in raw_targets.split(",") if t.strip())
        elif isinstance(raw_targets, (list, tuple)):
            targets = tuple(str(t).strip() for t in raw_targets if str(t).strip())
        else:
            raise ClosureOrderError("INVALID_CLOSURE_ORDER", "targets must be a list of strings")
        if scope_type != SCOPE_ALL and not targets:
            raise ClosureOrderError(
                "INVALID_CLOSURE_ORDER", f"{scope_type} closure requires non-empty targets"
            )
        if scope_type == SCOPE_ALL:
            targets = ()

        issued_dt = parse_closure_timestamp(raw.get("issued_at_utc"), default_now=True)
        received_dt = parse_closure_timestamp(raw.get("received_at_utc"), default_now=True)
        if now_utc is not None:
            received_dt = now_utc.astimezone(timezone.utc)
        issued_iso = _iso(issued_dt)
        received_iso = _iso(received_dt)
        issued_by = str(raw.get("issued_by") or raw.get("operator") or "closure-authority")
        reason = str(raw.get("reason") or "icefall closure order")
        payload = {
            "order_id": order_id,
            "scope_type": scope_type,
            "targets": list(targets),
            "issued_at_utc": issued_iso,
            "received_at_utc": received_iso,
            "issued_by": issued_by,
            "reason": reason,
        }

        existing = self.get_order(order_id)
        if existing is not None:
            snap = self.snapshot()
            return ClosureReceipt(
                order_id=order_id,
                seq_no=existing.seq_no,
                closure_version=snap.closure_version,
                closure_hash=snap.closure_hash,
                duplicate=True,
                late_arrival=False,
                applied=True,
                order=existing,
            )

        def _insert(conn: Any) -> tuple[int, str, bool]:
            last_row = conn.execute(
                "SELECT seq_no, order_hash, issued_at_utc FROM icefall_closure_orders "
                "ORDER BY seq_no DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last_row["order_hash"]) if last_row is not None else CLOSURE_GENESIS_HASH
            seq_no = int(
                conn.execute(
                    "SELECT COALESCE(MAX(seq_no), 0) + 1 FROM icefall_closure_orders"
                ).fetchone()[0]
            )
            order_hash = compute_closure_order_hash(
                seq_no, order_id, scope_type, targets, issued_iso, received_iso,
                issued_by, reason, prev_hash,
            )
            late = False
            if last_row is not None:
                try:
                    last_issued = parse_closure_timestamp(str(last_row["issued_at_utc"]))
                    late = issued_dt < last_issued
                except ClosureOrderError:
                    late = False
            conn.execute(
                """
                INSERT INTO icefall_closure_orders (
                    seq_no, order_id, scope_type, targets_json,
                    issued_at_utc, received_at_utc, issued_by, reason,
                    status, order_hash, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    seq_no, order_id, scope_type, json.dumps(list(targets), ensure_ascii=False),
                    issued_iso, received_iso, issued_by, reason,
                    CLOSURE_STATUS_ACTIVE, order_hash,
                    json.dumps(payload, sort_keys=True, ensure_ascii=False),
                ),
            )
            state_hash = order_hash
            conn.execute(
                """
                INSERT INTO icefall_closure_state (slot_id, closure_version, closure_hash, updated_at_utc)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(slot_id) DO UPDATE SET
                    closure_version = excluded.closure_version,
                    closure_hash = excluded.closure_hash,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (seq_no, state_hash, received_iso),
            )
            return seq_no, order_hash, late

        try:
            seq_no, order_hash, late = self._store.run_immediate(_insert)
        except sqlite3.IntegrityError:
            # Concurrent registration of the same order_id: the UNIQUE index is
            # the final idempotency guard; return the stored record as duplicate.
            existing = self.get_order(order_id)
            if existing is not None:
                snap = self.snapshot()
                return ClosureReceipt(
                    order_id=order_id,
                    seq_no=existing.seq_no,
                    closure_version=snap.closure_version,
                    closure_hash=snap.closure_hash,
                    duplicate=True,
                    late_arrival=False,
                    applied=True,
                    order=existing,
                )
            raise
        order = ClosureOrder(
            seq_no=seq_no,
            order_id=order_id,
            scope_type=scope_type,
            targets=targets,
            issued_at_utc=issued_iso,
            received_at_utc=received_iso,
            issued_by=issued_by,
            reason=reason,
            status=CLOSURE_STATUS_ACTIVE,
            order_hash=order_hash,
        )
        return ClosureReceipt(
            order_id=order_id,
            seq_no=seq_no,
            closure_version=seq_no,
            closure_hash=order_hash,
            duplicate=False,
            late_arrival=late,
            applied=True,
            order=order,
        )

    def register_orders(self, orders: Sequence[dict[str, Any]]) -> list[ClosureReceipt]:
        return [self.register_order(order) for order in orders]

    def matches_order(self, pitch: Any, order: ClosureOrder) -> bool:
        pitch_id = str(_field(pitch, "pitch_id") or "")
        sector = str(_field(pitch, "crag_sector") or "")
        aspect = normalize_aspect_code(_field(pitch, "aspect"))
        if order.scope_type == SCOPE_ALL:
            return True
        if order.scope_type == SCOPE_PITCH:
            return pitch_id in order.targets
        if order.scope_type == SCOPE_SECTOR:
            return sector in order.targets
        if order.scope_type == SCOPE_ASPECT:
            return aspect in tuple(normalize_aspect_code(t) for t in order.targets)
        return False

    def evaluate_pitch(
        self, pitch: Any, snapshot: ClosureSnapshot | None = None
    ) -> ClosurePitchDecision:
        snap = snapshot or self.snapshot()
        matched: list[ClosureOrder] = []
        for order in snap.orders:
            if self.matches_order(pitch, order):
                matched.append(order)
        if matched:
            return ClosurePitchDecision(
                pitch_id=str(_field(pitch, "pitch_id") or "UNKNOWN"),
                closed=True,
                matched_order_ids=tuple(o.order_id for o in matched),
                scope_types=tuple(o.scope_type for o in matched),
                reason_code=REASON_CLOSURE_EXCLUDED,
            )
        return ClosurePitchDecision(
            pitch_id=str(_field(pitch, "pitch_id") or "UNKNOWN"),
            closed=False,
            matched_order_ids=(),
            scope_types=(),
            reason_code=None,
        )

    def enforce(
        self,
        pitches: Sequence[Any],
        snapshot: ClosureSnapshot | None = None,
    ) -> ClosureEnforcementReport:
        snap = snapshot or self.snapshot()
        decisions = tuple(self.evaluate_pitch(pitch, snap) for pitch in pitches)
        closed_ids = tuple(d.pitch_id for d in decisions if d.closed)
        return ClosureEnforcementReport(
            closure_version=snap.closure_version,
            closure_hash=snap.closure_hash,
            decisions=decisions,
            closed_pitch_ids=closed_ids,
        )

    def partition(
        self,
        pitches: Sequence[Any],
        snapshot: ClosureSnapshot | None = None,
    ) -> tuple[list[Any], list[ClosurePitchDecision]]:
        report = self.enforce(pitches, snapshot)
        closed_by_id = {d.pitch_id: d for d in report.decisions if d.closed}
        open_pitches: list[Any] = []
        closed_decisions: list[ClosurePitchDecision] = []
        for pitch in pitches:
            pid = str(_field(pitch, "pitch_id") or "")
            decision = closed_by_id.get(pid)
            if decision is not None:
                closed_decisions.append(decision)
            else:
                open_pitches.append(pitch)
        return open_pitches, closed_decisions
