"""Sun-facing altitude thermal-depreciation adjudication contracts.

When the zero-degree isotherm rises, sun-facing ice segments sitting below the
isotherm experience an altitude-driven positive temperature delta.  A uniform
extra penalty would also push thick, ice-resilient sun routes out of the
schedule; the adjudicator therefore allocates the depreciation segment by
segment according to each pitch's ice-thickness reserve.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

DEFAULT_SUN_ASPECTS: tuple[str, ...] = ("S", "SW", "SE")

# Per-pitch adjudication outcome codes (stable string contract for journals/APIs).
DECISION_NOT_SUN_FACING = "NOT_SUN_FACING"
DECISION_NO_THERMAL_DELTA = "NO_ALTITUDE_THERMAL_DELTA"
DECISION_THIN_FULL_BEARING = "THIN_ICE_FULL_PENALTY"
DECISION_THICK_RELIEVED = "THICK_ICE_RELIEVED_BY_RESERVE"
DECISION_THICKNESS_GRADED = "THICKNESS_GRADED_BEARING"
DECISION_THICKNESS_UNKNOWN = "THICKNESS_UNKNOWN_CONSERVATIVE"
DECISION_DISABLED = "SUN_THERMAL_ADJUDICATION_DISABLED"


class SunThermalPolicyError(ValueError):
    """Raised when sun-thermal adjudication configuration is invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class SunThermalPolicy:
    """Configuration for the isotherm-lift sun-facing depreciation adjudication.

    Formula (all quantities explicit, no hidden state):

    ``delta_h_m = clamp(freezing_level_m - elevation_m, 0, max_altitude_delta_m)``
    ``delta_t_c = delta_h_m / 1000 * lapse_rate_c_per_km``
    ``bearing    = clamp((resilient_thickness_cm - t) /
                         (resilient_thickness_cm - thin_thickness_cm), 0, 1)``
                  (thin ice bears the full penalty, thick ice is relieved)
    ``penalty   = penalty_coef_per_c * delta_t_c * sun_flag * bearing``
    """

    enabled: bool = True
    sun_aspects: tuple[str, ...] = DEFAULT_SUN_ASPECTS
    lapse_rate_c_per_km: float = 6.5
    penalty_coef_per_c: float = 0.045
    thin_thickness_cm: float = 35.0
    resilient_thickness_cm: float = 70.0
    max_altitude_delta_m: float = 600.0

    @classmethod
    def from_raw(cls, raw: dict[str, Any] | None) -> "SunThermalPolicy":
        if not raw:
            return cls()
        if not isinstance(raw, dict):
            raise SunThermalPolicyError(
                "INVALID_SUN_THERMAL_POLICY",
                "sun_thermal_adjudication must be an object",
            )
        aspects_raw = raw.get("sun_aspects", DEFAULT_SUN_ASPECTS)
        if isinstance(aspects_raw, str):
            aspects = tuple(a.strip().upper() for a in aspects_raw.split(",") if a.strip())
        elif isinstance(aspects_raw, (list, tuple)):
            aspects = tuple(str(a).strip().upper() for a in aspects_raw if str(a).strip())
        else:
            raise SunThermalPolicyError(
                "INVALID_SUN_THERMAL_POLICY", "sun_aspects must be a list of aspect codes"
            )
        if not aspects:
            raise SunThermalPolicyError(
                "INVALID_SUN_THERMAL_POLICY", "sun_aspects must not be empty"
            )

        def _float(key: str, default: float) -> float:
            value = raw.get(key, default)
            try:
                return float(value)
            except (TypeError, ValueError) as exc:
                raise SunThermalPolicyError(
                    "INVALID_SUN_THERMAL_POLICY", f"{key} must be numeric, got {value!r}"
                ) from exc

        policy = cls(
            enabled=bool(raw.get("enabled", True)),
            sun_aspects=aspects,
            lapse_rate_c_per_km=_float("lapse_rate_c_per_km", 6.5),
            penalty_coef_per_c=_float("penalty_coef_per_c", 0.045),
            thin_thickness_cm=_float("thin_thickness_cm", 35.0),
            resilient_thickness_cm=_float("resilient_thickness_cm", 70.0),
            max_altitude_delta_m=_float("max_altitude_delta_m", 600.0),
        )
        policy.validate()
        return policy

    def validate(self) -> None:
        import math

        for name in (
            "lapse_rate_c_per_km",
            "penalty_coef_per_c",
            "thin_thickness_cm",
            "resilient_thickness_cm",
            "max_altitude_delta_m",
        ):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise SunThermalPolicyError(
                    "INVALID_SUN_THERMAL_POLICY", f"{name} must be finite numeric"
                )
        if self.lapse_rate_c_per_km < 0.0:
            raise SunThermalPolicyError(
                "INVALID_SUN_THERMAL_POLICY", "lapse_rate_c_per_km must be non-negative"
            )
        if self.penalty_coef_per_c < 0.0:
            raise SunThermalPolicyError(
                "INVALID_SUN_THERMAL_POLICY", "penalty_coef_per_c must be non-negative"
            )
        if self.max_altitude_delta_m <= 0.0:
            raise SunThermalPolicyError(
                "INVALID_SUN_THERMAL_POLICY", "max_altitude_delta_m must be positive"
            )
        if self.thin_thickness_cm <= 0.0:
            raise SunThermalPolicyError(
                "INVALID_SUN_THERMAL_POLICY", "thin_thickness_cm must be positive"
            )
        if self.resilient_thickness_cm <= self.thin_thickness_cm:
            raise SunThermalPolicyError(
                "INVALID_SUN_THERMAL_POLICY",
                "resilient_thickness_cm must exceed thin_thickness_cm",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "sun_aspects": list(self.sun_aspects),
            "lapse_rate_c_per_km": float(self.lapse_rate_c_per_km),
            "penalty_coef_per_c": float(self.penalty_coef_per_c),
            "thin_thickness_cm": float(self.thin_thickness_cm),
            "resilient_thickness_cm": float(self.resilient_thickness_cm),
            "max_altitude_delta_m": float(self.max_altitude_delta_m),
        }


@dataclass(frozen=True)
class SunThermalAdjudication:
    """Per-pitch verdict of how much isotherm-lift thermal depreciation it bears."""

    pitch_id: str
    aspect: str
    freezing_level_m: float
    elevation_m: float | None
    ice_thickness_cm: float | None
    altitude_delta_m: float
    thermal_delta_c: float
    sun_facing: bool
    thickness_bearing: float
    penalty: float
    decision_code: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "pitch_id": self.pitch_id,
            "aspect": self.aspect,
            "freezing_level_m": round(float(self.freezing_level_m), 4),
            "elevation_m": None if self.elevation_m is None else round(float(self.elevation_m), 4),
            "ice_thickness_cm": (
                None if self.ice_thickness_cm is None else round(float(self.ice_thickness_cm), 4)
            ),
            "altitude_delta_m": round(self.altitude_delta_m, 4),
            "thermal_delta_c": round(self.thermal_delta_c, 6),
            "sun_facing": bool(self.sun_facing),
            "thickness_bearing": round(self.thickness_bearing, 6),
            "sun_thermal_penalty": round(self.penalty, 8),
            "decision_code": self.decision_code,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SunThermalAdjudicationReport:
    """Deterministic adjudication ledger for one ranking run."""

    freezing_level_m: float
    policy: SunThermalPolicy
    decisions: tuple[SunThermalAdjudication, ...] = field(default_factory=tuple)

    @property
    def total_penalty(self) -> float:
        return sum(d.penalty for d in self.decisions)

    @property
    def adjudicated_pitch_ids(self) -> tuple[str, ...]:
        return tuple(d.pitch_id for d in self.decisions if d.penalty > 0.0)

    def decision_for(self, pitch_id: str) -> SunThermalAdjudication | None:
        for decision in self.decisions:
            if decision.pitch_id == pitch_id:
                return decision
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "freezing_level_m": round(float(self.freezing_level_m), 4),
            "policy": self.policy.to_dict(),
            "total_penalty": round(self.total_penalty, 8),
            "adjudicated_pitch_ids": list(self.adjudicated_pitch_ids),
            "decisions": [d.to_dict() for d in self.decisions],
        }
