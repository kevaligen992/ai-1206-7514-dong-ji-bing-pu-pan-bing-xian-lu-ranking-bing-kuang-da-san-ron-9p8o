"""Deterministic adjudication of isotherm-lift sun-facing thermal depreciation."""

from __future__ import annotations

import math
from typing import Any, Sequence

from .contracts import (
    DECISION_DISABLED,
    DECISION_NOT_SUN_FACING,
    DECISION_NO_THERMAL_DELTA,
    DECISION_THICKNESS_GRADED,
    DECISION_THICKNESS_UNKNOWN,
    DECISION_THICK_RELIEVED,
    DECISION_THIN_FULL_BEARING,
    SunThermalAdjudication,
    SunThermalAdjudicationReport,
    SunThermalPolicy,
)


def normalize_aspect(raw_aspect: Any) -> str:
    """Normalize an aspect token to uppercase compact code (``south`` -> ``S``)."""
    if raw_aspect is None:
        return ""
    text = str(raw_aspect).strip().upper().replace(" ", "")
    aliases = {
        "N": "N", "NORTH": "N", "北": "N",
        "NE": "NE", "NORTHEAST": "NE", "东北": "NE",
        "E": "E", "EAST": "E", "东": "E",
        "SE": "SE", "SOUTHEAST": "SE", "东南": "SE",
        "S": "S", "SOUTH": "S", "南": "S", "向阳": "S",
        "SW": "SW", "SOUTHWEST": "SW", "西南": "SW",
        "W": "W", "WEST": "W", "西": "W",
        "NW": "NW", "NORTHWEST": "NW", "西北": "NW",
    }
    return aliases.get(text, text)


def altitude_thermal_delta_c(
    elevation_m: float | None,
    freezing_level_m: float,
    lapse_rate_c_per_km: float,
    max_altitude_delta_m: float,
) -> tuple[float, float]:
    """Return ``(effective_altitude_delta_m, thermal_delta_c)``.

    The delta is the vertical distance of the pitch *below* the zero-degree
    isotherm (positive => warmer than freezing at the pitch).  It is clipped to
    the configured melt belt so absurd sensor offsets cannot dominate a score.
    """
    if elevation_m is None or not math.isfinite(float(elevation_m)):
        return 0.0, 0.0
    raw_delta = float(freezing_level_m) - float(elevation_m)
    if raw_delta <= 0.0 or not math.isfinite(raw_delta):
        return 0.0, 0.0
    cap = float(max_altitude_delta_m) if max_altitude_delta_m and max_altitude_delta_m > 0 else raw_delta
    effective_delta = min(raw_delta, cap)
    delta_c = (effective_delta / 1000.0) * float(lapse_rate_c_per_km)
    return effective_delta, delta_c


def thickness_bearing_factor(
    ice_thickness_cm: float | None,
    thin_thickness_cm: float,
    resilient_thickness_cm: float,
) -> tuple[float, str]:
    """Fraction of the raw thermal penalty the pitch must bear.

    Thin ice (``<= thin``) bears the full depreciation; ice with sufficient
    thickness (``>= resilient``) is adjudicated as resilient and relieved.
    Missing telemetry is handled conservatively (full bearing).
    """
    if ice_thickness_cm is None or not math.isfinite(float(ice_thickness_cm)):
        return 1.0, DECISION_THICKNESS_UNKNOWN
    thickness = float(ice_thickness_cm)
    if thickness <= float(thin_thickness_cm):
        return 1.0, DECISION_THIN_FULL_BEARING
    if thickness >= float(resilient_thickness_cm):
        return 0.0, DECISION_THICK_RELIEVED
    span = float(resilient_thickness_cm) - float(thin_thickness_cm)
    bearing = (float(resilient_thickness_cm) - thickness) / span
    return max(0.0, min(1.0, bearing)), DECISION_THICKNESS_GRADED


def _field(item: Any, name: str) -> Any:
    if isinstance(item, dict):
        return item.get(name)
    return getattr(item, name, None)


class SunMeltAdjudicator:
    """Stateless deterministic adjudicator for one ranking run's sun pitches."""

    def __init__(self, policy: SunThermalPolicy | None = None) -> None:
        self._policy = policy or SunThermalPolicy()
        self._policy.validate()

    @property
    def policy(self) -> SunThermalPolicy:
        return self._policy

    def adjudicate_one(
        self,
        pitch: Any,
        freezing_level_m: float,
        policy: SunThermalPolicy | None = None,
    ) -> SunThermalAdjudication:
        pol = policy or self._policy
        pol.validate()
        pitch_id = str(_field(pitch, "pitch_id") or "UNKNOWN")
        aspect = normalize_aspect(_field(pitch, "aspect"))
        elevation = _field(pitch, "elevation_m")
        thickness = _field(pitch, "ice_thickness_cm")
        elevation_f = None if elevation is None else float(elevation)
        thickness_f = None if thickness is None else float(thickness)
        freezing = float(freezing_level_m)

        sun_facing = aspect in tuple(pol.sun_aspects)
        delta_m, delta_c = altitude_thermal_delta_c(
            elevation_f, freezing, pol.lapse_rate_c_per_km, pol.max_altitude_delta_m
        )

        if not pol.enabled:
            return SunThermalAdjudication(
                pitch_id=pitch_id,
                aspect=aspect,
                freezing_level_m=freezing,
                elevation_m=elevation_f,
                ice_thickness_cm=thickness_f,
                altitude_delta_m=delta_m,
                thermal_delta_c=delta_c,
                sun_facing=sun_facing,
                thickness_bearing=0.0,
                penalty=0.0,
                decision_code=DECISION_DISABLED,
                reason="sun thermal adjudication disabled by policy",
            )

        if not sun_facing:
            return SunThermalAdjudication(
                pitch_id=pitch_id,
                aspect=aspect,
                freezing_level_m=freezing,
                elevation_m=elevation_f,
                ice_thickness_cm=thickness_f,
                altitude_delta_m=delta_m,
                thermal_delta_c=delta_c,
                sun_facing=False,
                thickness_bearing=0.0,
                penalty=0.0,
                decision_code=DECISION_NOT_SUN_FACING,
                reason=f"aspect {aspect or 'UNKNOWN'} outside sun aspects {list(pol.sun_aspects)}",
            )

        if delta_c <= 0.0:
            return SunThermalAdjudication(
                pitch_id=pitch_id,
                aspect=aspect,
                freezing_level_m=freezing,
                elevation_m=elevation_f,
                ice_thickness_cm=thickness_f,
                altitude_delta_m=0.0,
                thermal_delta_c=0.0,
                sun_facing=True,
                thickness_bearing=0.0,
                penalty=0.0,
                decision_code=DECISION_NO_THERMAL_DELTA,
                reason=(
                    f"elevation {elevation_f}m at/above freezing isotherm {freezing}m; "
                    "no positive altitude temperature delta"
                ),
            )

        bearing, code = thickness_bearing_factor(
            thickness_f, pol.thin_thickness_cm, pol.resilient_thickness_cm
        )
        penalty = float(pol.penalty_coef_per_c) * delta_c * bearing
        if code == DECISION_THIN_FULL_BEARING:
            reason = (
                f"thin ice {thickness_f}cm <= {pol.thin_thickness_cm}cm bears full "
                f"thermal depreciation delta_t={delta_c:.3f}C"
            )
        elif code == DECISION_THICK_RELIEVED:
            reason = (
                f"thick ice {thickness_f}cm >= {pol.resilient_thickness_cm}cm reserve "
                "relieved from added depreciation"
            )
        elif code == DECISION_THICKNESS_UNKNOWN:
            reason = "missing ice thickness telemetry; conservative full bearing"
        else:
            reason = (
                f"ice {thickness_f}cm graded between thin {pol.thin_thickness_cm}cm and "
                f"resilient {pol.resilient_thickness_cm}cm; bearing={bearing:.3f}"
            )
        return SunThermalAdjudication(
            pitch_id=pitch_id,
            aspect=aspect,
            freezing_level_m=freezing,
            elevation_m=elevation_f,
            ice_thickness_cm=thickness_f,
            altitude_delta_m=delta_m,
            thermal_delta_c=delta_c,
            sun_facing=True,
            thickness_bearing=bearing,
            penalty=penalty,
            decision_code=code,
            reason=reason,
        )

    def adjudicate(
        self,
        pitches: Sequence[Any],
        freezing_level_m: float,
        policy: SunThermalPolicy | None = None,
    ) -> SunThermalAdjudicationReport:
        pol = policy or self._policy
        decisions = tuple(self.adjudicate_one(p, freezing_level_m, pol) for p in pitches)
        return SunThermalAdjudicationReport(
            freezing_level_m=float(freezing_level_m),
            policy=pol,
            decisions=decisions,
        )
