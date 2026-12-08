"""Melt-timeliness schedule order (融冰时效排序单) document contract."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCHEDULE_KIND = "MELT_TIMELINESS_RANKING_ORDER"


@dataclass(frozen=True)
class MeltScheduleOrder:
    """The issued 融冰时效排序单 returned through the icefall scheduling entry."""

    schedule_id: str
    guide_id: str
    issued_at_utc: str
    status_code: str
    policy_version: int
    config_hash: str
    closure_version: int
    closure_hash: str
    climb_time_utc: str
    freezing_level_m: float
    lines: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    melt_excluded: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    closure_excluded: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    sun_adjudication: dict[str, Any] | None = None
    journal_entry: dict[str, Any] = field(default_factory=dict)
    sections: dict[str, Any] = field(default_factory=dict)
    release_enforcement: dict[str, Any] | None = None

    @property
    def pitch_ids(self) -> list[str]:
        return [str(line.get("pitch_id")) for line in self.lines]

    def to_dict(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "schedule_kind": SCHEDULE_KIND,
            "schedule_id": self.schedule_id,
            "guide_id": self.guide_id,
            "issued_at_utc": self.issued_at_utc,
            "status_code": self.status_code,
            "policy_version": self.policy_version,
            "config_hash": self.config_hash,
            "closure_version": self.closure_version,
            "closure_hash": self.closure_hash,
            "climb_time_utc": self.climb_time_utc,
            "freezing_level_m": self.freezing_level_m,
            "final_schedule": [dict(line) for line in self.lines],
            "melt_excluded": [dict(e) for e in self.melt_excluded],
            "excluded_pitches": [dict(e) for e in self.melt_excluded],
            "closure_excluded": [dict(e) for e in self.closure_excluded],
            "closure_exclusions": [dict(e) for e in self.closure_excluded],
            "sun_adjudication": self.sun_adjudication,
            "journal_entry": dict(self.journal_entry),
            "release_enforcement": self.release_enforcement,
        }
        for key, value in self.sections.items():
            document.setdefault(key, value)
        return document
