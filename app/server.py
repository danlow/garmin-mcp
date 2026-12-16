import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import dashboard, insights
from . import weather as wx
from .auth import Auth, Sessions
from .config import Config
from .db import Database
from .sources import make_source
from .sync import Syncer

HEALTH_KINDS = ["daily", "sleep", "hrv", "body_battery", "stress",
                "daily_hr", "spo2", "body_battery_intraday"]


def _day(value: str | None, default: date) -> date:
    if not value:
        return default
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"dates must be YYYY-MM-DD, got {value!r}")


def _day_range(start_date: str | None, end_date: str | None, default_days: int) -> tuple[date, date]:
    end = _day(end_date, date.today())
    start = _day(start_date, end - timedelta(days=default_days - 1))
    if start > end:
        raise ValueError("start_date is after end_date")
    return start, end


def _iso_bounds(start: date, end: date) -> tuple[str, str]:
    """Half-open local timestamp range covering whole days start..end."""
    return f"{start.isoformat()}T00:00:00", f"{(end + timedelta(days=1)).isoformat()}T00:00:00"


def build_server(db: Database, syncer: Syncer, sessions: Sessions) -> FastMCP:
    mcp = FastMCP(
        "garmin",
        instructions=(
            "Personal Garmin Connect data (activities and daily health), synced into a local "
            "database on a schedule. Dates are YYYY-MM-DD and times are the user's local time. "
            "Distances are metres, durations seconds, unless a tool says otherwise. "
            "Call sync_status if data looks stale. "
            "Enriched activities (detail endpoint + FIT laps/streams) are exposed via "
            "get_activity_splits/get_activity_detail; splits cadence is steps/min (FIT one-foot "
            "cadence doubled for runs). Training Readiness/Status and race predictions are not "
            "in Garmin's Personal API; get_recovery_context/get_efficiency_trend give derived proxies."
        ),
        host="0.0.0.0",
        stateless_http=True,
    )

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @mcp.custom_route("/health/sync", methods=["GET"])
    async def sync_health(_: Request) -> JSONResponse:
        """503 when the last successful Garmin sync is older than SYNC_STALE_MIN, for outside monitors."""
        overview = db.sync_overview()
        last_ok, last_run = overview["last_successful_sync"], overview["last_run"]
        age = round((datetime.now(timezone.utc) - datetime.fromisoformat(last_ok)).total_seconds() / 60) if last_ok else None
        fresh = age is not None and age <= syncer.stale_after_min
        running = bool(last_run and last_run["finished_at"] is None)
        return JSONResponse({
            "status": "ok" if fresh else "stale",
            "minutes_since_last_success": age,
            "stale_after_min": syncer.stale_after_min,
            "last_run": "running" if running else ("ok" if last_run and last_run["ok"] else "failed" if last_run else "never"),
            "last_error": None if running else (last_run or {}).get("error"),
        }, status_code=200 if fresh else 503)

    dashboard.register(mcp, db, sessions)

    @mcp.tool()
    def list_activities(
        start_date: str | None = None,
        end_date: str | None = None,
        activity_type: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """List activities, newest first. Defaults to the last 30 days.

        activity_type filters exactly (e.g. running, cycling, swimming, strength_training).
        """
        start, end = _day_range(start_date, end_date, 30)
        lo, hi = _iso_bounds(start, end)
        return db.list_activities(lo, hi, activity_type, max(1, min(limit, 200)))

    @mcp.tool()
    def get_activity(activity_id: str) -> dict[str, Any]:
        """Full stored summary for one activity, plus derived pace/efficiency/zone-coverage fields."""
        found = db.get_activity(activity_id)
        if found is None:
            raise ValueError(f"no activity with id {activity_id!r}")
        quality = insights.activity_quality(found["raw"])
        found["pace_s_per_km"] = quality.pop("pace_s_per_km")
        found["aerobic_efficiency"] = quality.pop("aerobic_efficiency")
        found["zone_coverage_pct"] = quality.pop("zone_coverage_pct")
        return found

    @mcp.tool()
    def get_health(
        start_date: str | None = None,
        end_date: str | None = None,
        kinds: list[str] | None = None,
    ) -> list[dict]:
        """Daily health summaries, oldest first. Defaults to the last 7 days.

        kinds: any of daily (steps, resting HR, calories), sleep, hrv, body_battery, stress.
        Omit to get all of them.
        """
        if kinds:
            unknown = sorted(set(kinds) - set(HEALTH_KINDS))
            if unknown:
                raise ValueError(f"unknown kinds {unknown}; valid: {HEALTH_KINDS}")
        start, end = _day_range(start_date, end_date, 7)
        return db.get_health(start.isoformat(), end.isoformat(), kinds)

    @mcp.tool()
    def training_totals(start_date: str | None = None, end_date: str | None = None) -> dict[str, Any]:
        """Totals per activity type (count, hours, km, calories). Defaults to the last 7 days."""
        start, end = _day_range(start_date, end_date, 7)
        lo, hi = _iso_bounds(start, end)
        return {"from": start.isoformat(), "to": end.isoformat(), "by_type": db.activity_totals(lo, hi)}

    @mcp.tool()
    def sync_status() -> dict[str, Any]:
        """When data was last synced from Garmin, whether it worked, and how much is stored."""
        return db.sync_overview()

    @mcp.tool()
    def sync_now(days_back: int = 3) -> dict[str, Any]:
        """Pull the last `days_back` days (1-90) from Garmin right away instead of waiting for the schedule."""
        return syncer.run(max(1, min(days_back, 90)))

    @mcp.tool()
    def get_activity_splits(activity_id: str, include_samples: bool = False) -> dict[str, Any]:
        """FIT-derived laps, km splits, timer pauses and data-quality flags for one activity.

        Requires enrichment (fetched automatically for recent activities on sync; see
        DETAIL_DAYS). Cadence is steps/min: FIT one-foot cadence doubled for runs.
        """
        enr = db.get_enrichment(activity_id)
        if enr is None or not enr["detail"]:
            raise ValueError(f"no enrichment stored for activity {activity_id!r}; "
                             "run sync_now or: docker exec garmin-mcp python -m app.backfill_details 30")
        out = {"activity_id": activity_id, "laps": enr["laps"], "km_splits": enr["km_splits"],
               "pauses": enr["pauses"], "session": enr["session"], "quality": enr["quality"],
               "fit_present": enr["fit_present"], "fit_error": enr["fit_error"],
               "fetched_at": enr["fetched_at"]}
        if include_samples:
            out["samples_10s"] = enr["samples_10s"]
        return out

    @mcp.tool()
    def get_activity_detail(activity_id: str) -> dict[str, Any]:
        """Activity summary plus detail-endpoint payload, derived quality, cached weather and local note."""
        found = db.get_activity(activity_id)
        if found is None:
            raise ValueError(f"no activity with id {activity_id!r}")
        enr = db.get_enrichment(activity_id)
        return {"activity": found,
                "detail": enr["detail"] if enr else None,
                "workouts": enr.get("workouts") if enr else None,
                "quality": enr["quality"] if enr else insights.activity_quality(found["raw"]),
                "weather": enr["weather"] if enr else None,
                "note": db.get_note(activity_id)}

    @mcp.tool()
    def get_hr_zones() -> dict[str, Any]:
        """Configured HR zones (floors per sport, max/resting HR used) from the last sync."""
        return {"zones": db.get_setting("hr_zones")}

    @mcp.tool()
    def get_recovery_context(day_date: str | None = None) -> dict[str, Any]:
        """One day's recovery picture: sleep (incl. naps/respiration/need), HRV, resting HR,
        Body Battery with intraday events, SpO2, that day's activities+notes, and derived
        acute:chronic load. Defaults to today. Daily-HR intraday values are counted, not dumped;
        fetch them with get_health(kind='daily_hr')."""
        target = _day(day_date, date.today())
        health = {h["kind"]: h["data"] for h in db.get_health(target.isoformat(), target.isoformat(), None)}
        prev = {h["kind"]: h["data"] for h in db.get_health((target - timedelta(days=1)).isoformat(),
                                                            (target - timedelta(days=1)).isoformat(), ["sleep"])}
        lo = (target - timedelta(days=34)).isoformat() + "T00:00:00"
        hi = (target + timedelta(days=1)).isoformat() + "T00:00:00"
        day_activities = db.list_activities(target.isoformat() + "T00:00:00", hi, None, 50)
        daily_hr = health.get("daily_hr") or {}
        return {
            "date": target.isoformat(),
            "sleep": health.get("sleep"), "sleep_previous_night": prev.get("sleep"),
            "hrv": health.get("hrv"), "daily": health.get("daily"),
            "body_battery": health.get("body_battery"),
            "body_battery_intraday": health.get("body_battery_intraday"),
            "stress": health.get("stress"), "spo2": health.get("spo2"),
            "daily_hr_summary": {"resting_hr": daily_hr.get("resting_hr"), "min_hr": daily_hr.get("min_hr"),
                                 "max_hr": daily_hr.get("max_hr"), "values_count": len(daily_hr.get("values") or [])},
            "activities": [{**a, "note": db.get_note(a["id"])} for a in day_activities],
            "acute_chronic_load": insights.acute_chronic_load(db.activities_with_raw(lo, hi), target),
        }

    @mcp.tool()
    def get_efficiency_trend(start_date: str | None = None, end_date: str | None = None,
                             activity_type: str = "running") -> dict[str, Any]:
        """Per-run pace/HR/aerobic-efficiency/cadence/VO2max rows, oldest first, with
        first-half vs second-half means. Defaults to the last 90 days.
        activity_type 'running' matches any type containing 'run'."""
        start, end = _day_range(start_date, end_date, 90)
        lo, hi = _iso_bounds(start, end)
        return insights.efficiency_trend(db.activities_with_raw(lo, hi), activity_type)

    @mcp.tool()
    def get_route_history(activity_id: str, radius_m: float = 200) -> dict[str, Any]:
        """Activities starting within radius_m of this activity's start point (same run types), newest first."""
        found = db.get_activity(activity_id)
        if found is None:
            raise ValueError(f"no activity with id {activity_id!r}")
        acts = db.activities_with_raw("0001-01-01T00:00:00", "9999-01-01T00:00:00")
        return {"activity_id": activity_id, "radius_m": radius_m,
                "matches": insights.route_matches(found["raw"], acts, radius_m)}

    @mcp.tool()
    def get_activity_weather(activity_id: str, refresh: bool = False) -> dict[str, Any]:
        """Historical weather (temp/humidity/dew point/apparent/wind/precip) over the activity
        window from the Open-Meteo archive, cached locally. Archive lags a few days, so very
        recent activities may report available=false."""
        found = db.get_activity(activity_id)
        if found is None:
            raise ValueError(f"no activity with id {activity_id!r}")
        enr = db.get_enrichment(activity_id)
        if enr and enr.get("weather") and not refresh:
            return {"activity_id": activity_id, "cached": True, "weather": enr["weather"]}
        raw = found["raw"]
        lat, lon = raw.get("startLatitude"), raw.get("startLongitude")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            return {"activity_id": activity_id, "available": False, "error": "activity has no start coordinates"}
        start = datetime.fromisoformat(found["start_time"])
        end = start + timedelta(seconds=found["duration_s"] or 3600)
        try:
            weather = wx.fetch_weather(lat, lon, start, end)
        except Exception as e:
            return {"activity_id": activity_id, "available": False, "error": f"{type(e).__name__}: {e}"}
        db.set_enrichment_weather(activity_id, weather)
        return {"activity_id": activity_id, "cached": False, "weather": weather}

    @mcp.tool()
    def set_activity_note(activity_id: str, intended: str | None = None, rpe: int | None = None,
                          note: str | None = None) -> dict[str, Any]:
        """Store a local subjective log against an activity (intended session, RPE 1-10, free note).
        Local only - never sent to Garmin. Omitted fields keep their stored values."""
        if db.get_activity(activity_id) is None:
            raise ValueError(f"no activity with id {activity_id!r}")
        if rpe is not None and not 1 <= rpe <= 10:
            raise ValueError("rpe must be between 1 and 10")
        return db.set_note(activity_id, intended, rpe, note)

    @mcp.tool()
    def get_activity_note(activity_id: str) -> dict[str, Any]:
        return db.get_note(activity_id) or {"activity_id": activity_id, "note": None}

    return mcp


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = Config.from_env()
    db = Database(cfg.db_path)
    source = make_source(cfg.source, cfg.garmin_api_key, cfg.detail_days)
    if cfg.source != "fake" and (n := db.purge_sample_data()):
        logging.info("removed %d sample-data rows", n)
    syncer = Syncer(db, source, cfg.sync_interval_min, cfg.initial_days, cfg.lookback_days,
                    cfg.stale_after_min, cfg.detail_days)
    syncer.start()
    sessions = Sessions(cfg.dashboard_username, cfg.dashboard_password, cfg.token)
    app = Auth(build_server(db, syncer, sessions).streamable_http_app(), cfg.token, sessions)
    uvicorn.run(app, host="0.0.0.0", port=cfg.port, log_level="info")


if __name__ == "__main__":
    main()
