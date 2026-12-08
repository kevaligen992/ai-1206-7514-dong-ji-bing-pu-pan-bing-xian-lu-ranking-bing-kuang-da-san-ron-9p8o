from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..pitch_safety_ranker.contracts import PitchRankItem
from ..sun_melt_adjudication.contracts import SunThermalAdjudicationReport


@dataclass(frozen=True)
class MeltWindowUtc:
    window_id: str
    start_utc: datetime
    end_utc: datetime
    severity: str = "HIGH"
    affected_aspects: tuple[str, ...] = ()
    reason: str = "solar_melt_hazard"

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "start_utc": self.start_utc.isoformat().replace("+00:00", "Z"),
            "end_utc": self.end_utc.isoformat().replace("+00:00", "Z"),
            "severity": self.severity,
            "affected_aspects": list(self.affected_aspects),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class MeltRerankPolicy:
    freshness_half_life_hours: float = 36.0
    safety_prob_weight: float = 0.62
    freshness_weight: float = 0.28
    delamination_penalty: float = 0.25
    global_blackout_windows: tuple[MeltWindowUtc, ...] = ()
    sun_thermal: Any = None  # SunThermalPolicy | None; None keeps legacy scoring exact


@dataclass(frozen=True)
class ExcludedMeltPitch:
    pitch_id: str
    aspect: str
    reason_code: str
    matched_window: MeltWindowUtc

    def to_dict(self) -> dict[str, Any]:
        return {
            "pitch_id": self.pitch_id,
            "aspect": self.aspect,
            "reason_code": self.reason_code,
            "matched_window": self.matched_window.to_dict(),
        }


@dataclass(frozen=True)
class RerankedPitchItem:
    pitch_id: str
    wi_grade: str
    slope_bucket: str
    ice_condition: str
    aspect: str
    safety_prob: float
    ice_age_hours: float
    freshness_decay: float
    final_score: float
    final_rank: int
    scatter_position: int
    crag_sector: str | None = None
    elevation_m: float | None = None
    ice_thickness_cm: float | None = None
    altitude_delta_m: float = 0.0
    thermal_delta_c: float = 0.0
    sun_facing: bool = False
    thickness_bearing: float = 0.0
    sun_thermal_penalty: float = 0.0
    adjudication_code: str = "SUN_THERMAL_NOT_APPLIED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "pitch_id": self.pitch_id,
            "wi_grade": self.wi_grade,
            "slope_bucket": self.slope_bucket,
            "ice_condition": self.ice_condition,
            "aspect": self.aspect,
            "safety_prob": round(self.safety_prob, 8),
            "ice_age_hours": self.ice_age_hours,
            "freshness_decay": round(self.freshness_decay, 8),
            "final_score": round(self.final_score, 8),
            "final_rank": self.final_rank,
            "scatter_position": self.scatter_position,
            "crag_sector": self.crag_sector,
            "elevation_m": None if self.elevation_m is None else round(self.elevation_m, 4),
            "ice_thickness_cm": (
                None if self.ice_thickness_cm is None else round(self.ice_thickness_cm, 4)
            ),
            "altitude_delta_m": round(self.altitude_delta_m, 4),
            "thermal_delta_c": round(self.thermal_delta_c, 6),
            "sun_facing": bool(self.sun_facing),
            "thickness_bearing": round(self.thickness_bearing, 6),
            "sun_thermal_penalty": round(self.sun_thermal_penalty, 8),
            "adjudication_code": self.adjudication_code,
        }


@dataclass(frozen=True)
class MeltRerankResult:
    climb_time_utc: str
    config_hash: str
    cache_hit: bool
    status_code: str
    surviving_pitches: tuple[RerankedPitchItem, ...] = field(default_factory=tuple)
    excluded_pitches: tuple[ExcludedMeltPitch, ...] = field(default_factory=tuple)
    adjudication_report: SunThermalAdjudicationReport | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "climb_time_utc": self.climb_time_utc,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "status_code": self.status_code,
            "surviving_pitches": [p.to_dict() for p in self.surviving_pitches],
            "excluded_pitches": [e.to_dict() for e in self.excluded_pitches],
            "sun_adjudication": (
                self.adjudication_report.to_dict() if self.adjudication_report is not None else None
            ),
        }
