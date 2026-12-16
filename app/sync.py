import logging
import threading
from datetime import date, datetime, timedelta, timezone

from .db import Database
from .sources import Source

log = logging.getLogger("garmin.sync")


class Syncer:
    """Pulls recent data from Garmin into SQLite on a timer, and on demand."""

    def __init__(self, db: Database, source: Source, interval_min: int, initial_days: int, lookback_days: int,
                 stale_after_min: int | None = None, detail_days: int = 30):
        self.db = db
        self.source = source
        self.interval_s = interval_min * 60
        # /health/sync reports "stale" after this long without a successful sync (default: 3 missed runs).
        self.stale_after_min = stale_after_min or max(30, 3 * interval_min)
        self.initial_days = initial_days
        self.lookback_days = lookback_days
        self.detail_days = detail_days
        self._run_lock = threading.Lock()
        self._stop = threading.Event()

    def enrich_activities(self, activities, force: bool = False) -> dict:
        """Fetch detail+FIT enrichment for activities not yet stored (or whose summary changed).

        Per-activity failures are logged and counted, never fatal to the sync: the summary
        data is already stored by then. Returns counts.
        """
        counts = {"enriched": 0, "enrichment_skipped": 0, "enrichment_failed": 0}
        for a in activities:
            summary_hash = self.db.summary_hash(a.raw)
            include_fit = a.distance_m is not None
            if not force and self._enrichment_current(a.id, summary_hash, include_fit):
                counts["enrichment_skipped"] += 1
                continue
            try:
                payload = self.source.fetch_activity_enrichment(a, include_fit=include_fit)
                self.db.upsert_enrichment(a.id, summary_hash, payload)
                counts["enriched"] += 1
            except Exception as e:
                log.warning("enrichment for activity %s failed: %s", a.id, e)
                counts["enrichment_failed"] += 1
        return counts

    def _enrichment_current(self, activity_id: str, summary_hash: str, include_fit: bool) -> bool:
        """True when stored enrichment matches this summary and is complete.

        A stored row whose FIT download/parse failed (fit_error, present=False) is retried:
        immediately for rate-limit errors, otherwise once a day (bounded calls if Garmin
        permanently refuses that file). Use backfill_details --force for an immediate retry.
        """
        existing = self.db.get_enrichment(activity_id)
        if existing is None or existing["summary_hash"] != summary_hash:
            return False
        if not include_fit or existing["fit_present"]:
            return True
        if "rate limit" in (existing["fit_error"] or ""):
            return False
        try:
            fetched = datetime.fromisoformat(existing["fetched_at"])
        except (TypeError, ValueError):
            return False
        return datetime.now(timezone.utc) - fetched < timedelta(days=1)

    def start(self) -> None:
        threading.Thread(target=self._loop, name="garmin-sync", daemon=True).start()

    def _loop(self) -> None:
        days = self.initial_days if self.db.is_empty() else self.lookback_days
        while not self._stop.is_set():
            self.run(days)
            days = self.lookback_days
            self._stop.wait(self.interval_s)

    def run(self, days_back: int) -> dict:
        """Sync the last `days_back` local days (today included). Skips if a sync is already running."""
        if not self._run_lock.acquire(blocking=False):
            return {"ok": False, "error": "a sync is already running"}
        run_id = self.db.start_sync_run()
        n_activities = n_days = 0
        try:
            today = date.today()
            first = today - timedelta(days=days_back - 1)

            activities = self.source.fetch_activities(first, today)
            n_activities = self.db.upsert_activities(activities)
            for day, summaries in sorted(self.source.fetch_health(first, today).items()):
                if summaries:
                    self.db.upsert_health(day, summaries)
                    n_days += 1

            try:
                zones = self.source.fetch_hr_zones()
                if zones:
                    self.db.upsert_setting("hr_zones", zones)
            except Exception as e:
                log.warning("HR zones fetch failed: %s", e)

            counts = {"enriched": 0, "enrichment_skipped": 0, "enrichment_failed": 0}
            if self.detail_days > 0:
                cutoff = (today - timedelta(days=self.detail_days - 1)).isoformat() + "T00:00:00"
                counts = self.enrich_activities([a for a in activities if a.start_time >= cutoff])

            self.db.finish_sync_run(run_id, True, n_activities, n_days, None)
            log.info("sync ok: %d activities, %d health days, %d enriched", n_activities, n_days, counts["enriched"])
            return {"ok": True, "activities": n_activities, "health_days": n_days,
                    "from": first.isoformat(), **counts}
        except Exception as e:
            self.db.finish_sync_run(run_id, False, n_activities, n_days, str(e))
            log.exception("sync failed")
            return {"ok": False, "error": str(e)}
        finally:
            self._run_lock.release()
