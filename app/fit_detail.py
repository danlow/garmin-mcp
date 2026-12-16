"""Per-activity detail derived from the original FIT file Garmin serves for download.

The Personal API JSON endpoints only carry activity summaries. Laps, per-second records,
timer pause events and the session record live in the FIT file
(GET /download-service/files/activity/{id}, a zip containing one .fit), so enrichment
parses that. Pure derivation (summarize_records) is separate from fitparse extraction
(parse_fit_bytes) so it can be unit-tested with synthetic records.

Cadence convention: FIT record/lap `cadence` is one-foot steps/min for running
(Garmin's summary `averageRunningCadenceInStepsPerMinute` is double). Laps carry
`avg_running_cadence` directly; where only `cadence` exists we double it for runs
and say so in the output (`cadence_basis`).
"""

import io
from datetime import datetime


def _r(value, digits=2):
    return round(value, digits) if isinstance(value, (int, float)) else value


def _avg(values):
    vals = [v for v in values if isinstance(v, (int, float))]
    return sum(vals) / len(vals) if vals else None


def _pause_intervals(events):
    """Timer stop_all -> next start pairs, in record-offset seconds."""
    pauses, stopped_at = [], None
    for ev in events:
        if ev.get("event") != "timer":
            continue
        if ev.get("event_type") == "stop_all":
            stopped_at = ev.get("t_offset_s")
        elif ev.get("event_type") == "start" and stopped_at is not None:
            if ev["t_offset_s"] > stopped_at:
                pauses.append({"start_offset_s": stopped_at, "end_offset_s": ev["t_offset_s"],
                               "duration_s": ev["t_offset_s"] - stopped_at})
            stopped_at = None
    return pauses


def summarize_records(records, laps_raw, events, sport=None, activity_type=None, bucket_s=10):
    """Derive laps, km splits, 10 s stream buckets, pauses and quality flags.

    Records are normalised dicts: t_offset_s (from first record), heart_rate,
    distance_m, speed_mps, cadence (raw FIT), power_w, temperature_c, altitude_m,
    has_gps. Laps are raw FIT lap dicts. Events are normalised timer events.
    """
    sport = (sport or "").lower()
    atype = (activity_type or "").lower()
    is_run = "run" in sport or "run" in atype
    cadence_factor = 2 if is_run else 1

    def cadence_spm(value, running_value=None):
        if isinstance(running_value, (int, float)):
            return round(running_value, 1)
        if isinstance(value, (int, float)):
            return round(value * cadence_factor, 1)
        return None

    laps = []
    for i, lap in enumerate(laps_raw):
        dist, timer = lap.get("total_distance"), lap.get("total_timer_time")
        elapsed = lap.get("total_elapsed_time")
        laps.append({
            "lap": i + 1,
            "trigger": lap.get("lap_trigger"),
            "elapsed_s": _r(elapsed, 1),
            "timer_s": _r(timer, 1),
            "stopped_s": _r(elapsed - timer, 1) if isinstance(elapsed, (int, float)) and isinstance(timer, (int, float)) else None,
            "distance_m": _r(dist, 1),
            "pace_s_per_km": round(timer / dist * 1000, 1) if dist and timer else None,
            "avg_hr": lap.get("avg_heart_rate"),
            "max_hr": lap.get("max_heart_rate"),
            "avg_speed_mps": _r(lap.get("enhanced_avg_speed") or lap.get("avg_speed")),
            "avg_cadence_spm": cadence_spm(lap.get("avg_cadence"), lap.get("avg_running_cadence")),
            "max_cadence_spm": cadence_spm(lap.get("max_cadence"), lap.get("max_running_cadence")),
            "avg_power_w": lap.get("avg_power"),
            "calories": lap.get("total_calories"),
            "avg_temperature_c": lap.get("avg_temperature"),
            "ascent_m": _r(lap.get("total_ascent"), 1),
            "time_standing_s": _r(lap.get("time_standing"), 1),
        })

    # Cumulative moving time per record (speed threshold), for moving-duration splits.
    moving_at = []
    acc = 0.0
    for i, rec in enumerate(records):
        if i:
            dt = rec["t_offset_s"] - records[i - 1]["t_offset_s"]
            if 0 < dt <= 30 and (records[i].get("speed_mps") or 0) > 0.3:
                acc += dt
        moving_at.append(acc)

    km_splits = []
    if records and isinstance(records[-1].get("distance_m"), (int, float)):
        seg_start_idx, seg_start_t, seg_start_moving = 0, records[0]["t_offset_s"], 0.0
        boundary = 1000.0
        total = records[-1]["distance_m"]
        idx = 0
        while boundary <= total:
            while idx < len(records) and (records[idx].get("distance_m") or 0) < boundary:
                idx += 1
            if idx >= len(records):
                break
            seg = records[seg_start_idx:idx + 1]
            km_splits.append({
                "km": int(boundary // 1000),
                "distance_m": round(boundary - (seg_start_idx and (records[seg_start_idx - 1].get("distance_m") or 0) or 0) if seg_start_idx else boundary, 1),
                "elapsed_s": records[idx]["t_offset_s"] - seg_start_t,
                "moving_s": round(moving_at[idx] - seg_start_moving, 1),
                "avg_hr": round(_avg([r.get("heart_rate") for r in seg]), 1) if _avg([r.get("heart_rate") for r in seg]) is not None else None,
                "avg_cadence_spm": round(_avg([r.get("cadence") for r in seg]) * cadence_factor, 1) if _avg([r.get("cadence") for r in seg]) is not None else None,
                "avg_power_w": round(_avg([r.get("power_w") for r in seg]), 1) if _avg([r.get("power_w") for r in seg]) is not None else None,
            })
            seg_start_idx, seg_start_t, seg_start_moving = idx + 1, records[idx]["t_offset_s"], moving_at[idx]
            boundary += 1000.0
        remainder = total - (boundary - 1000.0)
        if remainder >= 50 and seg_start_idx < len(records):
            seg = records[seg_start_idx:]
            prev_dist = records[seg_start_idx - 1].get("distance_m") or 0
            km_splits.append({
                "km": int((boundary - 1000) // 1000) + 1,
                "distance_m": round(total - prev_dist, 1),
                "elapsed_s": records[-1]["t_offset_s"] - seg_start_t,
                "moving_s": round(moving_at[-1] - seg_start_moving, 1),
                "avg_hr": round(_avg([r.get("heart_rate") for r in seg]), 1) if _avg([r.get("heart_rate") for r in seg]) is not None else None,
                "avg_cadence_spm": round(_avg([r.get("cadence") for r in seg]) * cadence_factor, 1) if _avg([r.get("cadence") for r in seg]) is not None else None,
                "avg_power_w": round(_avg([r.get("power_w") for r in seg]), 1) if _avg([r.get("power_w") for r in seg]) is not None else None,
            })

    pauses = _pause_intervals(events)
    pause_total = sum(p["duration_s"] for p in pauses)

    buckets = {}
    for rec in records:
        buckets.setdefault(int(rec["t_offset_s"] // bucket_s) * bucket_s, []).append(rec)
    samples = []
    for start in sorted(buckets):
        seg = buckets[start]
        samples.append({
            "t_s": start,
            "distance_m": _r(seg[-1].get("distance_m"), 1),
            "speed_mps": _r(_avg([r.get("speed_mps") for r in seg])),
            "heart_rate": round(_avg([r.get("heart_rate") for r in seg]), 1) if _avg([r.get("heart_rate") for r in seg]) is not None else None,
            "heart_rate_max": max([r["heart_rate"] for r in seg if isinstance(r.get("heart_rate"), (int, float))], default=None),
            "cadence_spm": round(_avg([r.get("cadence") for r in seg]) * cadence_factor, 1) if _avg([r.get("cadence") for r in seg]) is not None else None,
            "power_w": round(_avg([r.get("power_w") for r in seg]), 1) if _avg([r.get("power_w") for r in seg]) is not None else None,
            "temperature_c": round(_avg([r.get("temperature_c") for r in seg]), 1) if _avg([r.get("temperature_c") for r in seg]) is not None else None,
            "altitude_m": _r(_avg([r.get("altitude_m") for r in seg]), 1),
            "paused": any(p["start_offset_s"] < start + bucket_s and p["end_offset_s"] > start + bucket_s / 2 for p in pauses),
        })

    def coverage(key):
        if not records:
            return None
        have = sum(1 for r in records if isinstance(r.get(key), (int, float)))
        return round(have / len(records) * 100, 1)

    max_hr_rec = max((r for r in records if isinstance(r.get("heart_rate"), (int, float))),
                     key=lambda r: r["heart_rate"], default=None)
    quality = {
        "record_count": len(records),
        "hr_coverage_pct": coverage("heart_rate"),
        "cadence_coverage_pct": coverage("cadence"),
        "gps_coverage_pct": round(sum(1 for r in records if r.get("has_gps")) / len(records) * 100, 1) if records else None,
        "pause_total_s": round(pause_total, 1),
        "moving_total_s": round(moving_at[-1], 1) if moving_at else None,
        "max_hr_record": ({"hr": max_hr_rec["heart_rate"], "t_offset_s": max_hr_rec["t_offset_s"]} if max_hr_rec else None),
        "lap_count_stored": len(laps),
        "cadence_basis": "FIT cadence doubled for runs (one-foot -> steps/min); laps prefer avg_running_cadence" if is_run else "FIT cadence as recorded",
    }
    return {"laps": laps, "km_splits": km_splits, "samples_10s": samples, "pauses": pauses, "quality": quality}


_LAP_FIELDS = ["timestamp", "start_time", "total_elapsed_time", "total_timer_time", "total_distance",
               "avg_speed", "enhanced_avg_speed", "max_speed", "enhanced_max_speed", "avg_heart_rate",
               "max_heart_rate", "avg_cadence", "max_cadence", "avg_running_cadence", "max_running_cadence",
               "avg_power", "max_power", "total_calories", "avg_temperature", "max_temperature",
               "total_ascent", "total_descent", "event", "lap_trigger", "time_standing", "avg_stance_time",
               "avg_vertical_oscillation", "avg_vertical_ratio", "avg_step_length"]
_SESSION_FIELDS = ["start_time", "timestamp", "total_elapsed_time", "total_timer_time", "total_distance",
                   "avg_speed", "enhanced_avg_speed", "enhanced_max_speed", "avg_heart_rate", "max_heart_rate",
                   "avg_cadence", "avg_running_cadence", "avg_power", "max_power", "normalized_power",
                   "total_calories", "avg_temperature", "max_temperature", "min_temperature",
                   "total_ascent", "total_descent", "sport", "sub_sport", "num_laps", "time_standing",
                   "training_stress_score", "total_training_effect", "total_anaerobic_training_effect",
                   "avg_stance_time", "avg_vertical_oscillation", "avg_vertical_ratio", "avg_step_length"]


def _msg_dict(msg, names):
    out = {}
    for name in names:
        try:
            value = msg.get_value(name)
        except Exception:
            continue
        if value is None:
            continue
        if isinstance(value, datetime):
            value = value.isoformat(timespec="seconds")
        elif not isinstance(value, (str, int, float, bool)):
            value = str(value)
        out[name] = value
    return out


def parse_fit_bytes(data: bytes, activity_type: str | None = None) -> dict:
    """Parse FIT bytes (already unzipped) into laps/splits/samples/pauses/quality/session."""
    from fitparse import FitFile  # lazy: keeps the app importable where fitparse is absent

    fit = FitFile(io.BytesIO(data))
    raw_records = list(fit.get_messages("record"))
    records, t0 = [], None
    for msg in raw_records:
        ts = msg.get_value("timestamp")
        if ts is None:
            continue
        if t0 is None:
            t0 = ts
        records.append({
            "t_offset_s": int((ts - t0).total_seconds()),
            "heart_rate": msg.get_value("heart_rate"),
            "distance_m": msg.get_value("distance"),
            "speed_mps": msg.get_value("enhanced_speed") or msg.get_value("speed"),
            "cadence": msg.get_value("cadence"),
            "power_w": msg.get_value("power"),
            "temperature_c": msg.get_value("temperature"),
            "altitude_m": msg.get_value("enhanced_altitude") or msg.get_value("altitude"),
            "has_gps": msg.get_value("position_lat") is not None and msg.get_value("position_long") is not None,
        })

    laps_raw = [_msg_dict(m, _LAP_FIELDS) for m in fit.get_messages("lap")]
    session_msgs = list(fit.get_messages("session"))
    session = _msg_dict(session_msgs[0], _SESSION_FIELDS) if session_msgs else {}

    events = []
    for msg in fit.get_messages("event"):
        ts = msg.get_value("timestamp")
        if ts is None or t0 is None:
            continue
        ev = _msg_dict(msg, ["event", "event_type", "data", "timer_trigger"])
        ev["t_offset_s"] = int((ts - t0).total_seconds())
        ev["timestamp"] = ts.isoformat(timespec="seconds")
        events.append(ev)

    out = summarize_records(records, laps_raw, events,
                            sport=session.get("sport"), activity_type=activity_type)
    out["session"] = session
    out["record_start_local"] = t0.isoformat(timespec="seconds") if t0 else None
    return out
