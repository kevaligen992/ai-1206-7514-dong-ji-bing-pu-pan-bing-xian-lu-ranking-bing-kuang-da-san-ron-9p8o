from .contracts import (
    DEFAULT_SUN_ASPECTS,
    DECISION_NOT_SUN_FACING,
    DECISION_NO_THERMAL_DELTA,
    DECISION_THICKNESS_GRADED,
    DECISION_THICKNESS_UNKNOWN,
    DECISION_THICK_RELIEVED,
    DECISION_THIN_FULL_BEARING,
    SunThermalAdjudication,
    SunThermalAdjudicationReport,
    SunThermalPolicy,
    SunThermalPolicyError,
)
from .service import (
    SunMeltAdjudicator,
    altitude_thermal_delta_c,
    normalize_aspect,
    thickness_bearing_factor,
)

# Convenience alias for the adjudication service under a domain-oriented name.
SunThermalPenaltyAdjudicator = SunMeltAdjudicator

__all__ = [
    "DEFAULT_SUN_ASPECTS",
    "DECISION_NOT_SUN_FACING",
    "DECISION_NO_THERMAL_DELTA",
    "DECISION_THICKNESS_GRADED",
    "DECISION_THICKNESS_UNKNOWN",
    "DECISION_THICK_RELIEVED",
    "DECISION_THIN_FULL_BEARING",
    "SunMeltAdjudicator",
    "SunThermalPenaltyAdjudicator",
    "SunThermalAdjudication",
    "SunThermalAdjudicationReport",
    "SunThermalPolicy",
    "SunThermalPolicyError",
    "altitude_thermal_delta_c",
    "normalize_aspect",
    "thickness_bearing_factor",
]
