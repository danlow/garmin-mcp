"""Unit tests for FIT summarisation, derived insights, weather parsing and DB enrichment.

Run inside the container:  docker exec garmin-mcp python -m tests.activity_detail_test
"""

import tempfile
from datetime import date, datetime, timedelta

from app import insights, weather
from app.db import Database
from app.fit_detail import summarize_records
from app.models import Activity
from app.sources import FakeSource
from app.sync import Syncer


def check(cond, msg):
    if not cond:
        raise SystemExit(f"FAIL: {msg}")


# --- summarize_records on synthetic records/laps/events ---------------------------
records, dist = [], 0.0
for t in range(1200):  # 20 min; paused (speed 0, flat distance) from t=600 to 660
    paused = 600 <= t < 660
    speed = 0.0 if paused else 2.5
    dist += speed
    records.append({
        "t_offset_s": t, "heart_rate": None if t == 5 else 130 + (t % 20),
        "distance_m": round(dist, 1), "speed_mps": speed,
        "cadence": 80, "power_w": 280, "temperature_c": 29, "altitude_m": 10.0, "has_gps": t % 10 != 0,
    })
laps_raw = [
    {"total_distance": 1000.0, "total_timer_time": 400.0, "total_elapsed_time": 460.0,
     "avg_heart_rate": 135, "max_heart_rate": 150, "avg_cadence": 80, "avg_running_cadence": 161,
     "enhanced_avg_speed": 2.5, "lap_trigger": "distance", "avg_temperature": 29},
    {"total_distance": 1000.0, "total_timer_time": 400.0, "total_elapsed_time": 400.0,
     "avg_heart_rate": 140, "max_heart_rate": 155, "avg_cadence": 79, "enhanced_avg_speed": 2.5,
     "lap_trigger": "distance"},
]
events = [{"t_offset_s": 600, "event": "timer", "event_type": "stop_all"},
          {"t_offset_s": 660, "event": "timer", "event_type": "start"}]
out = summarize_records(records, laps_raw, events, sport="running")

check(out["laps"][0]["stopped_s"] == 60.0, f"lap stopped: {out['laps'][0]}")
check(out["laps"][0]["pace_s_per_km"] == 400.0, "lap pace from timer time")
check(out["laps"][0]["avg_cadence_spm"] == 161, "avg_running_cadence preferred")
check(out["laps"][1]["avg_cadence_spm"] == 158, "one-foot cadence doubled for runs")
check(out["pauses"] == [{"start_offset_s": 600, "end_offset_s": 660, "duration_s": 60}], f"pauses: {out['pauses']}")
check(len(out["km_splits"]) == 3, f"2 full km + remainder split expected: {out['km_splits']}")
check(out["km_splits"][0]["distance_m"] == 1000.0, "first km split distance")
check(out["quality"]["record_count"] == 1200, "record count")
check(out["quality"]["hr_coverage_pct"] == round(1199 / 1200 * 100, 1), f"hr coverage: {out['quality']}")
check(out["quality"]["pause_total_s"] == 60.0, "pause total")
check(out["quality"]["max_hr_record"]["t_offset_s"] is not None, "max hr record located")
check(len(out["samples_10s"]) == 120 and out["samples_10s"][0]["cadence_spm"] == 160.0, "10s samples, doubled cadence")
check(any(s["paused"] for s in out["samples_10s"]), "paused sample bucket flagged")
print("summarize_records: laps, km splits, pauses, samples, quality OK")


# --- insights ---------------------------------------------------------------------
raw = {"duration": 3722.0, "distance": 10006.0, "movingDuration": 3714.0, "elapsedDuration": 4653.0,
       "averageSpeed": 2.69, "averageHR": 128, "hrTimeInZone_1": 35.0, "hrTimeInZone_2": 23.0,
       "hrTimeInZone_3": 170.0, "lapCount": 11, "vO2MaxValue": 54, "activityName": "R",
       "averageRunningCadenceInStepsPerMinute": 166.0, "activityId": 1}
q = insights.activity_quality(raw, {"hr_coverage_pct": 99.0})
check(abs(q["pace_s_per_km"] - 372.0) < 1, f"pace: {q}")
check(q["zone_coverage_pct"] == round(228 / 3722 * 100, 1), f"broken-zone coverage flagged: {q}")
check(q["elapsed_minus_moving_s"] == 939.0 and q["fit"]["hr_coverage_pct"] == 99.0, "elapsed gap + fit quality")

def run(day, pace_hr, vo2=54):
    return {"start_time": f"{day}T07:00:00", "activity_type": "running", "duration_s": 3000.0,
            "distance_m": 10000.0,
            "raw": {"activityId": 1, "activityName": "R", "averageHR": pace_hr[1],
                    "averageSpeed": 10000 / 3000, "vO2MaxValue": vo2,
                    "averageRunningCadenceInStepsPerMinute": 165.0, "duration": 3000.0, "distance": 10000.0}}

trend = insights.efficiency_trend([run("2026-11-01", (360, 145)), run("2026-11-08", (350, 142)),
                                   run("2026-12-01", (320, 130)), run("2026-12-08", (310, 128))])
check(trend["summary"]["count"] == 4 and trend["summary"]["second_half"]["avg_hr"] < trend["summary"]["first_half"]["avg_hr"],
      f"trend halves: {trend['summary']}")

acts = [run("2026-12-10", (300, 140)), run("2026-12-15", (300, 140)), run("2026-12-16", (300, 140))]
load = insights.acute_chronic_load(acts, date(2026, 12, 16))
check(load["acute_7d_min"] == 150.0, f"acute load: {load}")  # 10th + 15th + 16th, 50 min each (window is target-6..target)

check(abs(insights.haversine_m(0, 0, 1, 0) - 111195) < 500, "haversine 1 degree latitude")
target = {"startLatitude": 1.35, "startLongitude": 103.87, "activityType": {"typeKey": "running"}, "activityId": 9}
near = {"start_time": "2026-12-01T07:00:00", "activity_type": "running", "duration_s": 3000.0, "distance_m": 10000.0,
        "raw": {**target, "activityId": 2, "activityName": "near"}}
far = {"start_time": "2026-12-02T07:00:00", "activity_type": "running", "duration_s": 3000.0, "distance_m": 10000.0,
       "raw": {"startLatitude": 1.45, "startLongitude": 103.87, "activityId": 3}}  # ~11 km away
matches = insights.route_matches(target, [near, far])
check(len(matches) == 1 and matches[0]["activity_id"] == "2", f"route matches: {matches}")
print("insights: quality, trend, acute:chronic, haversine, route OK")


# --- weather parsing ---------------------------------------------------------------
payload = {"timezone": "Asia/Singapore", "hourly": {
    "time": ["2026-12-16T21:00", "2026-12-16T22:00", "2026-12-16T23:00", "2026-12-17T00:00"],
    "temperature_2m": [29.0, 28.0, 27.0, 27.0], "relativehumidity_2m": [80, 85, 88, 90],
    "dew_point_2m": [25.0, 25.0, 25.0, 25.0], "apparent_temperature": [33.0, 32.0, 31.0, 31.0],
    "wind_speed_10m": [5.0, 8.0, 6.0, 4.0], "precipitation": [0.0, 0.1, 0.0, 0.0]}}
w = weather.parse_open_meteo(payload, datetime(2026, 12, 16, 21, 56), datetime(2026, 12, 16, 23, 13))
check(w["temperature_c"]["max"] == 29.0 and w["humidity_pct"]["max"] == 90 and w["window"]["hours"] == 4, f"weather: {w}")
print("weather: parse/aggregate OK")


# --- DB enrichment / notes / settings round-trip ----------------------------------
with tempfile.TemporaryDirectory() as tmp:
    db = Database(f"{tmp}/test.db")
    payload = {"detail": {"summaryDTO": {"averageHR": 115}}, "workouts": [],
               "laps": [{"lap": 1}], "km_splits": [{"km": 1}], "samples_10s": [{"t_s": 0}],
               "pauses": [], "session": {}, "quality": {"hr_coverage_pct": 100.0},
               "fit_present": True, "fit_error": None}
    db.upsert_enrichment("42", Database.summary_hash({"a": 1}), payload)
    db.set_enrichment_weather("42", {"temperature_c": {"max": 29.0}})
    db.upsert_enrichment("42", Database.summary_hash({"a": 2}), payload)  # re-enrich keeps weather
    enr = db.get_enrichment("42")
    check(enr["detail"]["summaryDTO"]["averageHR"] == 115 and enr["workouts"] == [], "enrichment detail/workouts")
    check(enr["weather"]["temperature_c"]["max"] == 29.0, "weather preserved across re-enrichment")
    check(db.get_enrichment_hash("42") == Database.summary_hash({"a": 2}), "hash updated")
    db.set_note("42", intended="easy long", rpe=4, note="hot")
    note = db.set_note("42", note="hotter")  # omitted fields kept
    check(note["intended"] == "easy long" and note["rpe"] == 4 and note["note"] == "hotter", f"note merge: {note}")
    db.upsert_setting("hr_zones", [{"sport": "default", "zone2Floor": 120}])
    check(db.get_setting("hr_zones")[0]["zone2Floor"] == 120, "setting round-trip")
    check(db.get_enrichment("missing") is None and db.get_note("missing") is None, "missing rows")
print("db: enrichment/weather/notes/settings OK")


# --- FakeSource enrichment shape ----------------------------------------------------
fake = FakeSource()
act = Activity(id="fake-run", start_time="2026-12-01T07:00:00", activity_type="running", name="Morning Run",
               duration_s=3600.0, distance_m=10000.0, avg_hr=140, calories=700, raw={})
enr = fake.fetch_activity_enrichment(act)
check(enr["fit_present"] and enr["laps"] and enr["km_splits"] and enr["samples_10s"], f"fake enrichment: {sorted(enr)}")
check(enr["quality"]["fit"]["record_count"] == 3600, "fake records summarised")
zones = fake.fetch_hr_zones()
check(zones and zones[0]["zone2Floor"] == 120, "fake zones")
health = fake.fetch_health(date(2026, 12, 1), date(2026, 12, 1))["2026-12-01"]
check(all(k in health for k in ("daily_hr", "spo2", "body_battery_intraday", "sleep")), f"fake health kinds: {sorted(health)}")
check("nap_s" in health["sleep"], "fake sleep extras")
print("fake source: enrichment/zones/health shapes OK")


# --- syncer enrichment retry logic --------------------------------------------------
with tempfile.TemporaryDirectory() as tmp:
    db = Database(f"{tmp}/sync.db")
    syncer = Syncer(db, FakeSource(), 0, 0, 0)
    raw = {"activityId": 7, "duration": 600.0, "distance": 2000.0}
    act = Activity(id="7", start_time="2026-12-01T07:00:00", activity_type="running", name="R",
                   duration_s=600.0, distance_m=2000.0, avg_hr=140, raw=raw)
    h = db.summary_hash(raw)
    check(syncer.enrich_activities([act])["enriched"] == 1, "first enrichment fetches")
    check(syncer.enrich_activities([act])["enrichment_skipped"] == 1, "unchanged summary skipped")
    check(syncer._enrichment_current("7", h, True), "complete enrichment is current")
    db.upsert_enrichment("7", h, {"detail": {}, "fit_present": False,
                                  "fit_error": "Garmin rate limit hit on /download-service"})  # transient
    check(not syncer._enrichment_current("7", h, True), "rate-limited FIT failure retries")
    db.upsert_enrichment("7", h, {"detail": {}, "fit_present": False,
                                  "fit_error": "RuntimeError: HTTP 406"})  # fetched just now: daily retry bound
    check(syncer._enrichment_current("7", h, True), "recent FIT failure waits a day")
    check(syncer._enrichment_current("7", h, False), "detail-only enrichment is complete without FIT")
print("syncer: enrichment skip/retry logic OK")

print("ALL OK")
