from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Sequence

from ..icegrade_div_mix.contracts import ScatteredPitchItem
from ..pitch_safety_ranker.contracts import PitchRankItem
from ..sun_melt_adjudication.contracts import (
    SunThermalAdjudication,
    SunThermalAdjudicationReport,
)
from ..sun_melt_adjudication.service import SunMeltAdjudicator
from .contracts import (
    ExcludedMeltPitch,
    MeltRerankPolicy,
    MeltRerankResult,
    MeltWindowUtc,
    RerankedPitchItem,
)


def to_utc_datetime(raw: str | datetime) -> datetime:
    if isinstance(raw, datetime):
        dt = raw
    else:
        text = str(raw).strip()
        if not text:
            raise ValueError("Empty timestamp for melt window")
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_in_half_open_window(instant_utc: datetime, start_utc: datetime, end_utc: datetime) -> bool:
    """Half-open interval membership [start_utc, end_utc) in UTC."""
    inst = to_utc_datetime(instant_utc)
    s_utc = to_utc_datetime(start_utc)
    e_utc = to_utc_datetime(end_utc)
    if e_utc <= s_utc:
        return False
    return s_utc <= inst < e_utc


def compute_freshness_decay(ice_age_hours: float, half_life_hours: float) -> float:
    if half_life_hours <= 0.0 or not math.isfinite(half_life_hours):
        raise ValueError(f"half_life_hours must be positive finite, got {half_life_hours}")
    age = max(0.0, float(ice_age_hours))
    return math.pow(2.0, -age / float(half_life_hours))


def parse_melt_window(raw: dict[str, object], fallback_id: str) -> MeltWindowUtc:
    start_dt = to_utc_datetime(str(raw["start"]))
    end_dt = to_utc_datetime(str(raw["end"]))
    if end_dt <= start_dt:
        raise ValueError(f"Melt window {fallback_id} end must exceed start: {raw}")
    aspects_raw = raw.get("affected_aspects", ())
    aspects = tuple(str(a).upper() for a in aspects_raw) if isinstance(aspects_raw, (list, tuple)) else ()
    return MeltWindowUtc(
        window_id=str(raw.get("window_id", fallback_id)),
        start_utc=start_dt,
        end_utc=end_dt,
        severity=str(raw.get("severity", "HIGH")).upper(),
        affected_aspects=aspects,
        reason=str(raw.get("reason", "solar_melt_hazard")),
    )


class MeltAgeRerankService:
    """Excludes pitches inside half-open UTC melt windows and reranks by ice freshness."""

    def __init__(
        self,
        policy: MeltRerankPolicy | None = None,
        config_hash: str = "default-policy-v1",
    ) -> None:
        self._policy = policy or MeltRerankPolicy()
        self._config_hash = config_hash
        self._cache: dict[str, MeltRerankResult] = {}
        self._invalidation_count = 0

    @property
    def config_hash(self) -> str:
        return self._config_hash

    @property
    def policy(self) -> MeltRerankPolicy:
        return self._policy

    def invalidate_cache(
        self, new_config_hash: str, new_policy: MeltRerankPolicy | None = None
    ) -> int:
        cleared = len(self._cache)
        self._cache.clear()
        self._config_hash = new_config_hash
        if new_policy is not None:
            self._policy = new_policy
        self._invalidation_count += 1
        return cleared

    def cache_stats(self) -> dict[str, object]:
        return {
            "config_hash": self._config_hash,
            "entries": len(self._cache),
            "invalidation_count": self._invalidation_count,
        }

    def _find_matching_window(
        self,
        pitch: PitchRankItem,
        climb_dt_utc: datetime,
        policy: MeltRerankPolicy | None = None,
    ) -> MeltWindowUtc | None:
        active_policy = policy or self._policy
        for idx, raw_win in enumerate(pitch.solar_melt_windows):
            win = parse_melt_window(raw_win, fallback_id=f"{pitch.pitch_id}-win-{idx + 1}")
            if is_in_half_open_window(climb_dt_utc, win.start_utc, win.end_utc):
                return win
        pitch_aspect = pitch.aspect.upper()
        for gwin in active_policy.global_blackout_windows:
            if gwin.affected_aspects and pitch_aspect not in gwin.affected_aspects:
                continue
            if is_in_half_open_window(climb_dt_utc, gwin.start_utc, gwin.end_utc):
                return gwin
        return None

    def _sun_policy_sig(self, policy: MeltRerankPolicy) -> dict[str, object] | None:
        sun = policy.sun_thermal
        if sun is None:
            return None
        return {
            "enabled": bool(sun.enabled),
            "aspects": list(sun.sun_aspects),
            "lapse": sun.lapse_rate_c_per_km,
            "coef": sun.penalty_coef_per_c,
            "thin": sun.thin_thickness_cm,
            "resilient": sun.resilient_thickness_cm,
            "max_delta": sun.max_altitude_delta_m,
        }

    def _build_cache_key(
        self,
        climb_dt_utc: datetime,
        items: Sequence[ScatteredPitchItem | PitchRankItem],
        config_hash: str,
        policy: MeltRerankPolicy,
        freezing_level_m: float | None,
    ) -> str:
        item_sigs = []
        for entry in items:
            pitch = entry.pitch if isinstance(entry, ScatteredPitchItem) else entry
            pos = entry.scatter_position if isinstance(entry, ScatteredPitchItem) else pitch.rank_index
            item_sigs.append(
                {
                    "id": pitch.pitch_id,
                    "pos": pos,
                    "prob": round(pitch.safety_prob, 10),
                    "age": pitch.ice_age_hours,
                    "aspect": pitch.aspect,
                    "windows": list(pitch.solar_melt_windows),
                    "sector": getattr(pitch, "crag_sector", None),
                    "elev": getattr(pitch, "elevation_m", None),
                    "thick": getattr(pitch, "ice_thickness_cm", None),
                }
            )
        payload = {
            "config_hash": config_hash,
            "climb_time_utc": climb_dt_utc.isoformat(),
            "half_life": policy.freshness_half_life_hours,
            "rerank_weights": [
                policy.safety_prob_weight,
                policy.freshness_weight,
                policy.delamination_penalty,
            ],
            "freezing_level_m": freezing_level_m,
            "sun_thermal": self._sun_policy_sig(policy),
            "items": item_sigs,
        }
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
        return f"{config_hash}:{digest}"

    def rerank(
        self,
        items: Sequence[ScatteredPitchItem | PitchRankItem],
        climb_time_utc: str | datetime,
        use_cache: bool = True,
        *,
        policy: MeltRerankPolicy | None = None,
        config_hash: str | None = None,
        freezing_level_m: float | None = None,
    ) -> MeltRerankResult:
        """Rerank a queue.

        ``policy``/``config_hash`` pin the exact policy snapshot for this run so
        a concurrent publish/rollback mutating the shared service cannot mix
        old and new half-lives (or weights) inside one ranking.  When omitted the
        service's current mutable policy/hash is used (legacy direct-call path).
        """
        climb_dt = to_utc_datetime(climb_time_utc)
        effective_policy = policy or self._policy
        effective_hash = config_hash or self._config_hash
        cache_key = self._build_cache_key(
            climb_dt, items, effective_hash, effective_policy, freezing_level_m
        )
        if use_cache and cache_key in self._cache:
            cached = self._cache[cache_key]
            return MeltRerankResult(
                climb_time_utc=cached.climb_time_utc,
                config_hash=cached.config_hash,
                cache_hit=True,
                status_code=cached.status_code,
                surviving_pitches=cached.surviving_pitches,
                excluded_pitches=cached.excluded_pitches,
                adjudication_report=cached.adjudication_report,
            )

        adjudicator = SunMeltAdjudicator(effective_policy.sun_thermal) if effective_policy.sun_thermal is not None else None

        excluded: list[ExcludedMeltPitch] = []
        scored: list[tuple[float, int, PitchRankItem, float, SunThermalAdjudication | None]] = []

        for idx, entry in enumerate(items):
            pitch = entry.pitch if isinstance(entry, ScatteredPitchItem) else entry
            scatter_pos = (
                entry.scatter_position if isinstance(entry, ScatteredPitchItem) else idx + 1
            )
            matched = self._find_matching_window(pitch, climb_dt, effective_policy)
            if matched is not None:
                excluded.append(
                    ExcludedMeltPitch(
                        pitch_id=pitch.pitch_id,
                        aspect=pitch.aspect,
                        reason_code="MELT_HAZARD_WINDOW_EXCLUDED",
                        matched_window=matched,
                    )
                )
                continue
            decay = compute_freshness_decay(
                pitch.ice_age_hours, effective_policy.freshness_half_life_hours
            )
            diversity_tie_bonus = max(0.0, 0.05 * (1.0 - (scatter_pos - 1) / max(1, len(items))))
            score = (
                effective_policy.safety_prob_weight * pitch.safety_prob
                + effective_policy.freshness_weight * decay
                - effective_policy.delamination_penalty * pitch.delamination_risk
                + diversity_tie_bonus
            )
            adjudication = None
            if adjudicator is not None and freezing_level_m is not None:
                adjudication = adjudicator.adjudicate_one(pitch, freezing_level_m)
                score -= adjudication.penalty
            scored.append((score, scatter_pos, pitch, decay, adjudication))

        adjudication_report: SunThermalAdjudicationReport | None = None
        if adjudicator is not None and freezing_level_m is not None:
            decisions = tuple(
                row[4] for row in scored if row[4] is not None
            )
            adjudication_report = SunThermalAdjudicationReport(
                freezing_level_m=float(freezing_level_m),
                policy=effective_policy.sun_thermal,
                decisions=decisions,
            )

        scored.sort(key=lambda row: (-row[0], row[1], row[2].pitch_id))
        surviving = tuple(
            RerankedPitchItem(
                pitch_id=pitch.pitch_id,
                wi_grade=pitch.wi_grade,
                slope_bucket=pitch.slope_bucket,
                ice_condition=pitch.ice_condition,
                aspect=pitch.aspect,
                safety_prob=pitch.safety_prob,
                ice_age_hours=pitch.ice_age_hours,
                freshness_decay=decay,
                final_score=score,
                final_rank=rank_idx + 1,
                scatter_position=scatter_pos,
                crag_sector=getattr(pitch, "crag_sector", None),
                elevation_m=getattr(pitch, "elevation_m", None),
                ice_thickness_cm=getattr(pitch, "ice_thickness_cm", None),
                altitude_delta_m=(adj.altitude_delta_m if adj is not None else 0.0),
                thermal_delta_c=(adj.thermal_delta_c if adj is not None else 0.0),
                sun_facing=(adj.sun_facing if adj is not None else False),
                thickness_bearing=(adj.thickness_bearing if adj is not None else 0.0),
                sun_thermal_penalty=(adj.penalty if adj is not None else 0.0),
                adjudication_code=(
                    adj.decision_code if adj is not None else "SUN_THERMAL_NOT_APPLIED"
                ),
            )
            for rank_idx, (score, scatter_pos, pitch, decay, adj) in enumerate(scored)
        )

        status_code = "ALL_EXCLUDED_MELT_HAZARD" if not surviving else "OK"
        result = MeltRerankResult(
            climb_time_utc=climb_dt.isoformat().replace("+00:00", "Z"),
            config_hash=effective_hash,
            cache_hit=False,
            status_code=status_code,
            surviving_pitches=surviving,
            excluded_pitches=tuple(excluded),
            adjudication_report=adjudication_report,
        )
        if use_cache:
            self._cache[cache_key] = result
        return result
