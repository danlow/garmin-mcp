"""Backfill activity detail+FIT enrichment and per-day health extras (daily HR / SpO2 /
intraday Body Battery), which normal syncs only fetch for the DETAIL_DAYS window.

  docker exec garmin-mcp python -m app.backfill_details 30                 # sync + enrich last 30 days
  docker exec garmin-mcp python -m app.backfill_details 180 --enrich-days 180  # enrich 180 days (slow: ~2 Garmin calls per run, ~100/min limit)
  docker exec garmin-mcp python -m app.backfill_details --activity-id 25415075774 [--force]

Per-day health extras are fetched by Syncer.run(days) only when days <= DETAIL_DAYS;
pass --enrich-days >= days for a long stretch. The FIT/detail fetch itself is paceset
by Garmin's ~100 requests/minute limit; failures are counted, not fatal.
"""

import argparse
import logging
import sys
import time

from .config import Config
from .db import Database
from .models import Activity
from .sources import make_source
from .sync import Syncer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("days", nargs="?", type=int, default=30, help="days of history to sync (default 30)")
    parser.add_argument("--enrich-days", type=int, default=None,
                        help="fetch detail/FIT + per-day health extras for this many recent days (default: DETAIL_DAYS)")
    parser.add_argument("--activity-id", default=None, help="enrich just this one stored activity")
    parser.add_argument("--force", action="store_true", help="re-fetch even if the stored summary is unchanged")
    parser.add_argument("--pace-s", type=float, default=2.0, help="seconds to sleep between enrichment fetches (default 2.0; each fetch is ~3 API calls)")
    args = parser.parse_args()

    cfg = Config.from_env()
    detail_days = args.enrich_days if args.enrich_days is not None else cfg.detail_days
    db = Database(cfg.db_path)
    source = make_source(cfg.source, cfg.garmin_api_key, detail_days)
    syncer = Syncer(db, source, 0, 0, 0, detail_days=detail_days)

    if args.activity_id:
        row = db.get_activity(args.activity_id)
        if row is None:
            raise SystemExit(f"no activity with id {args.activity_id!r}")
        activity = Activity(id=row["id"], start_time=row["start_time"], activity_type=row["activity_type"] or "other",
                            name=row["name"] or "", duration_s=row["duration_s"], distance_m=row["distance_m"],
                            avg_hr=row["avg_hr"], calories=row["calories"], raw=row["raw"])
        if not args.force and syncer._enrichment_current(activity.id, db.summary_hash(activity.raw),
                                                          activity.distance_m is not None):
            print("already enriched for this summary; pass --force to re-fetch")
            return
        payload = source.fetch_activity_enrichment(activity, include_fit=activity.distance_m is not None)
        db.upsert_enrichment(activity.id, db.summary_hash(activity.raw), payload)
        print({"activity_id": activity.id, "laps": len(payload.get("laps") or []),
               "km_splits": len(payload.get("km_splits") or []),
               "samples_10s": len(payload.get("samples_10s") or []),
               "fit_present": payload.get("fit_present"), "fit_error": payload.get("fit_error")})
        return

    # Pace enrichment fetches under Garmin's rate limit by wrapping the source call.
    original = source.fetch_activity_enrichment

    def paced(activity, include_fit=True):
        try:
            return original(activity, include_fit)
        finally:
            time.sleep(args.pace_s)

    source.fetch_activity_enrichment = paced  # type: ignore[method-assign]
    result = syncer.run(args.days)
    print(result)
    sys.exit(0 if result.get("ok") else 1)


if __name__ == "__main__":
    main()
