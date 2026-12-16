"""Training analysis for the dashboard, from the full Garmin activity summaries.

Uses Garmin's own per-activity fields: trainingEffectLabel (primary benefit), aerobic and
anaerobic training effect, hrTimeInZone_1..5, splitSummaries, fastestSplit_*, and strength
summarizedExerciseSets.
"""

import math
from collections import defaultdict
from datetime import date, timedelta

# Garmin's primary-benefit labels, grouped into five intensity levels (low to high).
BENEFIT_GROUPS = {
    "RECOVERY": "recovery",
    "AEROBIC_BASE": "base",
    "TEMPO": "tempo", "LACTATE_THRESHOLD": "tempo", "THRESHOLD": "tempo",
    "VO2MAX": "vo2max",
    "ANAEROBIC_CAPACITY": "anaerobic", "SPEED": "anaerobic", "SPRINT": "anaerobic",
}
QUALITY_BENEFITS = {"tempo", "vo2max", "anaerobic"}
LONG_RUN_KM = 10
LONG_RUN_MIN = 75


def benefit_group(raw: dict) -> str:
    return BENEFIT_GROUPS.get(raw.get("trainingEffectLabel") or "", "unrated")


def is_run(activity_type: str | None) -> bool:
    return "run" in (activity_type or "")


def is_strength(activity_type: str | None) -> bool:
    return "strength" in (activity_type or "")


def run_kind(a: dict) -> str:
    """quality (intervals or a hard primary benefit), long (10 km+ or 75 min+), otherwise easy."""
    raw = a["raw"]
    has_intervals = any(s.get("splitType") == "INTERVAL_ACTIVE" for s in raw.get("splitSummaries") or [])
    if has_intervals or benefit_group(raw) in QUALITY_BENEFITS:
        return "quality"
    if (a["distance_m"] or 0) >= LONG_RUN_KM * 1000 or (a["duration_s"] or 0) >= LONG_RUN_MIN * 60:
        return "long"
    return "easy"


def _add(d: dict, key: str, value: float, digits: int = 2) -> None:
    d[key] = round(d.get(key, 0) + value, digits)


def add_daily(days: dict[str, dict], activities: list[dict]) -> None:
    """Add per-day insight fields to the dashboard's day rows (keyed by YYYY-MM-DD)."""
    for row in days.values():
        row.update({"benefit_h": {}, "zones_min": [0, 0, 0, 0, 0], "run_km": {},
                    "strength": {"sessions": 0, "sets": 0, "reps": 0}})
    for a in activities:
        row = days.get(a["start_time"][:10])
        if row is None:
            continue
        raw = a["raw"]
        if a["duration_s"]:
            _add(row["benefit_h"], benefit_group(raw), a["duration_s"] / 3600)
        for i in range(5):
            row["zones_min"][i] = round(row["zones_min"][i] + (raw.get(f"hrTimeInZone_{i + 1}") or 0) / 60, 1)
        if is_run(a["activity_type"]):
            _add(row["run_km"], run_kind(a), (a["distance_m"] or 0) / 1000)
        if is_strength(a["activity_type"]):
            s = row["strength"]
            s["sessions"] += 1
            s["sets"] += raw.get("activeSets") or raw.get("totalSets") or 0
            s["reps"] += raw.get("totalReps") or 0


def summary(activities: list[dict], n_days: int) -> dict:
    """Period-level insight numbers for the tiles and panels."""
    zones = [sum(a["raw"].get(f"hrTimeInZone_{i}") or 0 for a in activities) / 60 for i in range(1, 6)]
    zone_total = sum(zones)
    pct = lambda v: round(100 * v / zone_total) if zone_total else None
    aerobic = [a["raw"]["aerobicTrainingEffect"] for a in activities if a["raw"].get("aerobicTrainingEffect")]
    anaerobic = [a["raw"].get("anaerobicTrainingEffect") or 0 for a in activities if a["raw"].get("aerobicTrainingEffect")]
    avg = lambda v: round(sum(v) / len(v), 1) if v else None

    runs = [a for a in activities if is_run(a["activity_type"])]
    kinds = defaultdict(int)
    for r in runs:
        kinds[run_kind(r)] += 1
    best = lambda field: min((r["raw"][field] for r in runs if r["raw"].get(field)), default=None)

    strength = [a for a in activities if is_strength(a["activity_type"])]
    exercises: dict[str, dict] = defaultdict(lambda: {"sets": 0, "reps": 0})
    for s in strength:
        for ex in s["raw"].get("summarizedExerciseSets") or []:
            name = ex.get("category") or "UNKNOWN"
            exercises[name]["sets"] += ex.get("sets") or 0
            exercises[name]["reps"] += ex.get("reps") or 0
    top = sorted(({"exercise": k, **v} for k, v in exercises.items()), key=lambda e: -e["sets"])[:8]

    weeks = n_days / 7
    return {
        "zones_min": [round(z) for z in zones],
        "intensity_pct": {"easy": pct(zones[0] + zones[1]), "moderate": pct(zones[2]), "hard": pct(zones[3] + zones[4])},
        "aerobic_te": avg(aerobic),
        "anaerobic_te": avg(anaerobic),
        "runs": {
            "count": len(runs),
            "per_week": round(len(runs) / weeks, 1),
            "km": round(sum(r["distance_m"] or 0 for r in runs) / 1000, 1),
            "longest_km": round(max((r["distance_m"] or 0 for r in runs), default=0) / 1000, 1),
            "easy": kinds["easy"], "long": kinds["long"], "quality": kinds["quality"],
            "best_1k_s": best("fastestSplit_1000"),
            "best_5k_s": best("fastestSplit_5000"),
            "best_10k_s": best("fastestSplit_10000"),
        },
        "strength": {
            "sessions": len(strength),
            "per_week": round(len(strength) / weeks, 1),
            "sets": sum(s["raw"].get("activeSets") or s["raw"].get("totalSets") or 0 for s in strength),
            "reps": sum(s["raw"].get("totalReps") or 0 for s in strength),
            "top_exercises": top,
        },
    }


# --- Derived per-activity metrics, trends, load and route history -------------------
# Everything below is computed from stored Garmin summaries (no extra API calls).
# The Personal API has no Training Readiness/Status or race predictions (unofficial
# tier only); acute:chronic load and aerobic efficiency here are the derived proxies.

def _mean(values):
    vals = [v for v in values if isinstance(v, (int, float))]
    return round(sum(vals) / len(vals), 3) if vals else None


def activity_quality(raw: dict, fit_quality: dict | None = None) -> dict:
    """Data-quality/completeness flags for one activity summary (+ FIT quality if parsed)."""
    duration, distance = raw.get("duration"), raw.get("distance")
    moving = raw.get("movingDuration")
    zone_total = sum(raw.get(f"hrTimeInZone_{i}") or 0 for i in range(1, 6))
    out = {
        "pace_s_per_km": round(duration / distance * 1000, 1) if duration and distance else None,
        "moving_pace_s_per_km": round(moving / distance * 1000, 1) if moving and distance else None,
        "elapsed_minus_moving_s": round(raw["elapsedDuration"] - moving, 1)
            if isinstance(raw.get("elapsedDuration"), (int, float)) and isinstance(moving, (int, float)) else None,
        "zone_total_s": round(zone_total, 1) if zone_total else None,
        "zone_coverage_pct": round(zone_total / duration * 100, 1) if duration and zone_total else None,
        "aerobic_efficiency": round(raw["averageSpeed"] / raw["averageHR"], 4)
            if raw.get("averageSpeed") and raw.get("averageHR") else None,
        "lap_count_summary": raw.get("lapCount"),
    }
    if fit_quality:
        out["fit"] = fit_quality
    return out


def efficiency_trend(activities: list[dict], activity_type: str = "running") -> dict:
    """Per-run pace/HR/efficiency/VO2max rows (oldest first) plus first-vs-second-half means.

    `activities` is db.activities_with_raw(...) output. activity_type "running" matches
    any type containing "run" (running, track_running, trail_running).
    """
    rows = []
    for a in activities:
        if activity_type == "running":
            if "run" not in (a["activity_type"] or ""):
                continue
        elif a["activity_type"] != activity_type:
            continue
        raw, dist, dur = a["raw"], a["distance_m"], a["duration_s"]
        if not dist or not dur:
            continue
        rows.append({
            "date": a["start_time"][:10],
            "activity_id": str(raw.get("activityId")) if raw.get("activityId") is not None else None,
            "name": raw.get("activityName"),
            "distance_km": round(dist / 1000, 2),
            "pace_s_per_km": round(dur / dist * 1000, 1),
            "avg_hr": raw.get("averageHR"),
            "aerobic_efficiency": round(raw["averageSpeed"] / raw["averageHR"], 4)
                if raw.get("averageSpeed") and raw.get("averageHR") else None,
            "cadence_spm": round(raw["averageRunningCadenceInStepsPerMinute"], 1)
                if isinstance(raw.get("averageRunningCadenceInStepsPerMinute"), (int, float)) else None,
            "vo2max": raw.get("vO2MaxValue"),
            "zone_coverage_pct": activity_quality(raw)["zone_coverage_pct"],
        })
    rows.sort(key=lambda r: r["date"])
    half = len(rows) // 2

    def block(part):
        return {"pace_s_per_km": _mean([r["pace_s_per_km"] for r in part]),
                "avg_hr": _mean([r["avg_hr"] for r in part]),
                "aerobic_efficiency": _mean([r["aerobic_efficiency"] for r in part]),
                "cadence_spm": _mean([r["cadence_spm"] for r in part]),
                "vo2max": _mean([r["vo2max"] for r in part])}

    return {"activity_type": activity_type, "runs": rows,
            "summary": {"count": len(rows),
                        "first_half": block(rows[:half]) if half else block(rows),
                        "second_half": block(rows[half:]) if half else None}}


def acute_chronic_load(activities: list[dict], target: date) -> dict:
    """Acute (last 7 days incl. target) vs chronic (mean of the 3 prior 7-day blocks) minutes."""
    by_day = defaultdict(float)
    for a in activities:
        if a["duration_s"]:
            by_day[date.fromisoformat(a["start_time"][:10])] += a["duration_s"] / 60

    def week(start):
        return round(sum(by_day.get(start + timedelta(days=i), 0.0) for i in range(7)), 1)

    acute = week(target - timedelta(days=6))
    prior = [week(target - timedelta(days=6 + 7 * i)) for i in (1, 2, 3)]
    chronic = round(sum(prior) / 3, 1) if prior else None
    return {"acute_7d_min": acute, "chronic_7d_min": chronic,
            "prior_weeks_min": prior,
            "ratio": round(acute / chronic, 2) if chronic else None,
            "note": "derived from stored durations; Garmin Training Readiness is not in the Personal API"}


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(h)))


def route_matches(target_raw: dict, activities: list[dict], radius_m: float = 200) -> list[dict]:
    """Activities starting within radius_m of the target's start point, newest first."""
    lat, lon = target_raw.get("startLatitude"), target_raw.get("startLongitude")
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        return []
    is_run = "run" in (target_raw.get("activityType") or {}).get("typeKey", "")
    out = []
    for a in activities:
        raw = a["raw"]
        if is_run and "run" not in (a["activity_type"] or ""):
            continue
        la, lo = raw.get("startLatitude"), raw.get("startLongitude")
        if not isinstance(la, (int, float)) or not isinstance(lo, (int, float)):
            continue
        dist = haversine_m(lat, lon, la, lo)
        if dist <= radius_m:
            out.append({"activity_id": str(raw.get("activityId")) if raw.get("activityId") is not None else None,
                        "date": a["start_time"][:10], "name": raw.get("activityName"),
                        "distance_km": round(a["distance_m"] / 1000, 2) if a["distance_m"] else None,
                        "duration_min": round(a["duration_s"] / 60, 1) if a["duration_s"] else None,
                        "avg_hr": raw.get("averageHR"),
                        "start_distance_m": round(dist, 1)})
    return sorted(out, key=lambda r: r["date"], reverse=True)
