"""Icefall closure-order contracts.

Closure orders are append-only, monotonic operational records.  Once a record has
arrived it is enforced on every schedule release; late records (carrying an old
``issued_at_utc``) only grow the active closure set and can never rewrite or
restore pre-closure schedule results.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCOPE_PITCH = "PITCH"
SCOPE_SECTOR = "SECTOR"
SCOPE_ASPECT = "ASPECT"
SCOPE_ALL = "ALL"
CLOSURE_SCOPES: tuple[str, ...] = (SCOPE_PITCH, SCOPE_SECTOR, SCOPE_ASPECT, SCOPE_ALL)

REASON_CLOSURE_EXCLUDED = "ICEFALL_CLOSURE_ORDER_EXCLUDED"
CLOSURE_STATUS_ACTIVE = "ACTIVE"


class ClosureOrderError(ValueError):
    """Raised when a closure order record is malformed or conflicts with state."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ClosureOrder:
    seq_no: int
    order_id: str
    scope_type: str
    targets: tuple[str, ...]
    issued_at_utc: str
    received_at_utc: str
    issued_by: str
    reason: str
    status: str = CLOSURE_STATUS_ACTIVE
    order_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "order_id": self.order_id,
            "scope_type": self.scope_type,
            "targets": list(self.targets),
            "issued_at_utc": self.issued_at_utc,
            "received_at_utc": self.received_at_utc,
            "issued_by": self.issued_by,
            "reason": self.reason,
            "status": self.status,
            "order_hash": self.order_hash,
        }


@dataclass(frozen=True)
class ClosureReceipt:
    order_id: str
    seq_no: int
    closure_version: int
    closure_hash: str
    duplicate: bool
    late_arrival: bool
    applied: bool
    order: ClosureOrder | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "seq_no": self.seq_no,
            "closure_version": self.closure_version,
            "closure_hash": self.closure_hash,
            "duplicate": bool(self.duplicate),
            "late_arrival": bool(self.late_arrival),
            "applied": bool(self.applied),
            "order": self.order.to_dict() if self.order is not None else None,
        }


@dataclass(frozen=True)
class ClosureSnapshot:
    """Immutable closure set pinned for one ranking/release run."""

    closure_version: int
    closure_hash: str
    orders: tuple[ClosureOrder, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "closure_version": self.closure_version,
            "closure_hash": self.closure_hash,
            "order_count": len(self.orders),
            "orders": [o.to_dict() for o in self.orders],
        }


@dataclass(frozen=True)
class ClosurePitchDecision:
    pitch_id: str
    closed: bool
    matched_order_ids: tuple[str, ...]
    scope_types: tuple[str, ...]
    reason_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pitch_id": self.pitch_id,
            "closed": bool(self.closed),
            "matched_order_ids": list(self.matched_order_ids),
            "scope_types": list(self.scope_types),
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class ClosureEnforcementReport:
    closure_version: int
    closure_hash: str
    decisions: tuple[ClosurePitchDecision, ...]
    closed_pitch_ids: tuple[str, ...]

    def decision_for(self, pitch_id: str) -> ClosurePitchDecision | None:
        for decision in self.decisions:
            if decision.pitch_id == pitch_id:
                return decision
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "closure_version": self.closure_version,
            "closure_hash": self.closure_hash,
            "closed_pitch_ids": list(self.closed_pitch_ids),
            "decisions": [d.to_dict() for d in self.decisions],
        }
