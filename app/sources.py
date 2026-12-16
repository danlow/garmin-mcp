"""Where data comes from. Everything else in the app only talks to the `Source` interface."""

import io
import logging
import random
import threading
import time as clock
import zipfile
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterator, Protocol

import httpx

from . import insights
from .fit_detail import parse_fit_bytes, summarize_records
from .models import Activity

log = logging.getLogger("garmin.source")

# Health summaries for one day, keyed by kind: daily, sleep, hrv, body_battery, stress.
DayHealth = dict[str, dict]


class Source(Protocol):
    def fetch_activities(self, first: date, last: date) -> list[Activity]:
        """Activities whose local start date falls in first..last inclusive."""

    def fetch_health(self, first: date, last: date) -> dict[str, DayHealth]:
        """Health summaries per local day ("YYYY-MM-DD") in first..last inclusive.
        Days and kinds Garmin has no data for are left out."""

    def fetch_activity_enrichment(self, activity: Activity, include_fit: bool = True) -> dict:
        """Detail-endpoint payload plus, optionally, laps/splits/streams parsed from the FIT file."""

    def fetch_hr_zones(self) -> list:
        """The user's configured HR zones (floors per sport), for interpreting zone minutes."""


def _chunks(first: date, last: date, max_days: int) -> Iterator[tuple[str, str]]:
    """Split first..last into inclusive ranges of at most max_days (Garmin caps range lengths)."""
    while first <= last:
        end = min(last, first + timedelta(days=max_days - 1))
        yield first.isoformat(), end.isoformat()
        first = end + timedelta(days=1)


def _local_time(value) -> str | None:
    """Garmin's *Local timestamps arrive as epoch ms of the local wall-clock time; render them as ISO."""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return value


def _round(value, digits: int = 1):
    return round(value, digits) if isinstance(value, float) else value


def _sleep_need(value) -> dict | None:
    """Garmin sleep-need object -> the three useful fields (minutes, feedback), nothing else."""
    if not isinstance(value, dict):
        return None
    return {"baseline_min": value.get("baseline"), "actual_min": value.get("actual"),
            "feedback": value.get("feedback")}


def _clean(d: dict) -> dict:
    """Drop missing values; an all-empty summary becomes {} so it isn't stored."""
    return {k: v for k, v in d.items() if v is not None}


class GarminApiSource:
    """Garmin Connect Personal API (https://personal.connectapi.garmin.com).

    Auth: the personal API key is exchanged for an access token (valid 24 h, no refresh
    tokens) at the token endpoint with `Authorization: ApiKey <key>`; data calls send
    `Authorization: Bearer <token>`. A new token is fetched when the old one expires or is
    rejected.
    """

    BASE_URL = "https://personal.connectapi.garmin.com"
    TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
    TOKEN_TTL_S = 24 * 3600
    PAGE_SIZE = 99

    def __init__(self, api_key: str, transport: httpx.BaseTransport | None = None, detail_days: int = 30):
        if not api_key:
            raise SystemExit("GARMIN_SOURCE=garmin needs GARMIN_API_KEY set in .env")
        self._api_key = api_key
        self._detail_days = detail_days
        self._token: str | None = None
        self._token_expires = 0.0
        self._token_lock = threading.Lock()
        self._http = httpx.Client(base_url=self.BASE_URL, timeout=30, transport=transport,
                                  headers={"Accept": "application/json"})

    # --- auth -----------------------------------------------------------

    def _access_token(self) -> str:
        with self._token_lock:
            if self._token and clock.time() < self._token_expires - 600:
                return self._token
            r = self._request_token()
            if r.status_code in (401, 403):
                raise RuntimeError(
                    f"Garmin rejected the API key (HTTP {r.status_code}). It may be mistyped, deleted or "
                    "expired; create a new one on Garmin Connect Web and update GARMIN_API_KEY.")
            r.raise_for_status()
            self._token, ttl = self._parse_token(r)
            self._token_expires = clock.time() + ttl
            log.info("got a new Garmin access token, valid ~%d h", ttl // 3600)
            return self._token

    def _request_token(self) -> httpx.Response:
        # The token endpoint answers 406 to "Accept: application/json", so accept anything here.
        return self._http.post(self.TOKEN_PATH, headers={"Authorization": f"ApiKey {self._api_key}", "Accept": "*/*"})

    def _parse_token(self, r: httpx.Response) -> tuple[str, int]:
        # The docs don't show the response body, so accept the usual shapes.
        if "json" not in r.headers.get("content-type", ""):
            token = r.text.strip().strip('"')
            if token:
                return token, self.TOKEN_TTL_S
            raise RuntimeError("Garmin's token endpoint returned an empty response")
        body = r.json()
        if isinstance(body, str) and body:
            return body, self.TOKEN_TTL_S
        if isinstance(body, dict):
            for key in ("access_token", "accessToken", "token"):
                if isinstance(body.get(key), str) and body[key]:
                    ttl = body.get("expires_in") or body.get("expiresIn")
                    return body[key], int(ttl) if isinstance(ttl, (int, float)) and ttl > 0 else self.TOKEN_TTL_S
            # Field names only, never values: this may hold the token under a name we don't know.
            raise RuntimeError(f"unrecognised token response from Garmin, fields: {sorted(body)}")
        raise RuntimeError(f"unrecognised token response from Garmin ({type(body).__name__})")

    def _raw_get(self, path: str, params: dict | None = None, accept: str = "application/json") -> httpx.Response | None:
        for attempt in (1, 2):
            r = self._http.get(path, params=params,
                               headers={"Authorization": f"Bearer {self._access_token()}", "Accept": accept})
            if r.status_code == 401 and attempt == 1:
                self._token = None  # expired or revoked early: get a fresh one and retry once
                continue
            if r.status_code == 429:
                raise RuntimeError(f"Garmin rate limit hit on {path}; will retry on the next scheduled sync")
            if r.status_code == 204:
                return None
            if r.status_code >= 400:
                raise RuntimeError(f"Garmin {path} answered HTTP {r.status_code}: {r.text[:200]}")
            return r
        raise RuntimeError(f"Garmin keeps rejecting the access token on {path}")

    def _get(self, path: str, params: dict | None = None):
        r = self._raw_get(path, params)
        return r.json() if r is not None and r.content else None

    def _get_bytes(self, path: str, params: dict | None = None) -> bytes | None:
        # The download endpoint 406s application/json (like the token endpoint); */* works.
        r = self._raw_get(path, params, accept="*/*")
        return r.content if r is not None else None

    # --- activities -----------------------------------------------------

    def fetch_activities(self, first: date, last: date) -> list[Activity]:
        out: list[Activity] = []
        offset = 0
        while True:
            page = self._get("/activitylist-service/activities/search/activities", {
                "startDate": first.isoformat(), "endDate": last.isoformat(),
                "start": offset, "limit": self.PAGE_SIZE, "sortOrder": "asc",
            }) or []
            out.extend(self._activity(a) for a in page if a.get("activityId") is not None)
            if len(page) < self.PAGE_SIZE:
                return out
            offset += self.PAGE_SIZE

    @staticmethod
    def _activity(a: dict) -> Activity:
        started = (a.get("startTimeLocal") or a.get("startTimeGMT") or "").replace(" ", "T")[:19]
        return Activity(
            id=str(a["activityId"]),
            start_time=started,
            activity_type=(a.get("activityType") or {}).get("typeKey") or "other",
            name=a.get("activityName") or "",
            duration_s=_round(a.get("duration")),
            distance_m=_round(a.get("distance")) or None,
            avg_hr=a.get("averageHR"),
            calories=a.get("calories"),
            raw=a,
        )

    def fetch_activity_enrichment(self, activity: Activity, include_fit: bool = True) -> dict:
        detail = self._get(f"/activity-service/activity/{activity.id}") or {}
        workouts = self._get(f"/activity-service/activity/{activity.id}/workouts") or []
        payload = {"detail": detail, "workouts": workouts, "laps": [], "km_splits": [],
                   "samples_10s": [], "pauses": [], "session": {}, "fit_present": False, "fit_error": None}
        if include_fit:
            try:
                blob = self._get_bytes(f"/download-service/files/activity/{activity.id}")
                if blob:
                    with zipfile.ZipFile(io.BytesIO(blob)) as z:
                        fit_names = [n for n in z.namelist() if n.lower().endswith(".fit")]
                        if not fit_names:
                            raise ValueError(f"download zip has no .fit entry: {z.namelist()}")
                        parsed = parse_fit_bytes(z.read(fit_names[0]), activity.activity_type)
                    payload.update(parsed)
                    payload["fit_present"] = True
            except Exception as e:  # detail is still useful without a parseable FIT
                payload["fit_error"] = f"{type(e).__name__}: {e}"
                log.warning("activity %s: FIT enrichment failed: %s", activity.id, e)
        payload["quality"] = insights.activity_quality(activity.raw, payload.get("quality"))
        return payload

    def fetch_hr_zones(self) -> list:
        return self._get("/biometric-service/heartRateZones/v2") or []

    # --- health ---------------------------------------------------------

    def fetch_health(self, first: date, last: date) -> dict[str, DayHealth]:
        out: dict[str, DayHealth] = defaultdict(dict)

        def put(day: str | None, kind: str, summary: dict) -> None:
            summary = _clean(summary)
            if day and summary:
                out[day[:10]][kind] = summary

        for a, b in _chunks(first, last, 365):  # daily summaries: up to 1 year per call
            body = self._get("/usersummary-service/v2/dailysummaries", {"startDate": a, "endDate": b}) or {}
            for d in body.get("data") or []:
                day = d.get("calendarDate")
                hr, cal = d.get("heartRate") or {}, d.get("calories") or {}
                steps = (d.get("movement") or {}).get("steps") or {}
                put(day, "daily", {
                    "steps": steps.get("value"), "steps_goal": steps.get("goal"),
                    "distance_m": steps.get("distanceInMeters"),
                    "resting_hr": hr.get("restingValue"), "min_hr": hr.get("minValue"), "max_hr": hr.get("maxValue"),
                    "active_calories": cal.get("burnedActive"), "total_calories": cal.get("burnedTotal"),
                })
                s = d.get("stress") or {}
                put(day, "stress", {"avg": s.get("avgLevel"), "max": s.get("maxLevel"), "qualifier": s.get("qualifier")})
                bb = d.get("bodyBattery") or {}
                put(day, "body_battery", {
                    "charged": bb.get("chargedValue"), "drained": bb.get("drainedValue"),
                    "highest": bb.get("maxValue"), "lowest": bb.get("minValue"), "end_of_day": bb.get("endOfDayValue"),
                })

        for a, b in _chunks(first, last, 31):  # sleep: max 31 days per call
            for s in self._get("/sleep-service/sleep/dailySleepSummariesByDate", {"startDate": a, "endDate": b}) or []:
                if not s.get("sleepTimeSeconds"):
                    continue
                put(s.get("calendarDate"), "sleep", {
                    "duration_s": s.get("sleepTimeSeconds"), "deep_s": s.get("deepSleepSeconds"),
                    "light_s": s.get("lightSleepSeconds"), "rem_s": s.get("remSleepSeconds"),
                    "awake_s": s.get("awakeSleepSeconds"),
                    "score": ((s.get("sleepScores") or {}).get("overall") or {}).get("value"),
                    "avg_hr": s.get("avgHeartRate"), "avg_stress": s.get("avgSleepStress"),
                    "start_local": _local_time(s.get("sleepStartTimestampLocal")),
                    "end_local": _local_time(s.get("sleepEndTimestampLocal")),
                    "nap_s": s.get("napTimeSeconds"), "awake_count": s.get("awakeCount"),
                    "respiration_avg": s.get("averageRespirationValue"),
                    "respiration_min": s.get("lowestRespirationValue"),
                    "respiration_max": s.get("highestRespirationValue"),
                    # sleepNeed/nextSleepNeed are objects {baseline, actual (minutes), feedback, ...}
                    # plus profile/device ids we deliberately drop:
                    "sleep_need": _sleep_need(s.get("sleepNeed")),
                    "next_sleep_need": _sleep_need(s.get("nextSleepNeed")),
                    "unmeasurable_s": s.get("unmeasurableSleepSeconds"),
                })

        for a, b in _chunks(first, last, 28):  # HRV: range limit undocumented, stay conservative
            body = self._get(f"/hrv-service/hrv/daily/{a}/{b}") or {}
            for h in body.get("hrvSummaries") or []:
                base = h.get("baseline") or {}
                put(h.get("calendarDate"), "hrv", {
                    "last_night_avg_ms": h.get("lastNightAvg"), "weekly_avg_ms": h.get("weeklyAvg"),
                    "status": h.get("status"),
                    "baseline_low_ms": base.get("balancedLow"), "baseline_high_ms": base.get("balancedUpper"),
                })

        # Per-day extras (intraday HR, SpO2, intraday Body Battery): one call per day for
        # the first two, so only for short/detail windows - a 180-day first sync stays cheap.
        # app/backfill_details.py can fill a longer stretch explicitly.
        if self._detail_days > 0 and (last - first).days + 1 <= self._detail_days:
            def safe_get(path, params=None):
                try:
                    return self._get(path, params)
                except Exception as e:
                    log.warning("detail health %s failed: %s", path, e)
                    return None

            day = first
            while day <= last:
                iso = day.isoformat()
                hr = safe_get("/wellness-service/wellness/dailyHeartRate", {"date": iso}) or {}
                if hr.get("heartRateValues"):
                    put(iso, "daily_hr", {
                        "resting_hr": hr.get("restingHeartRate"), "min_hr": hr.get("minHeartRate"),
                        "max_hr": hr.get("maxHeartRate"),
                        "seven_day_avg_resting_hr": hr.get("lastSevenDaysAvgRestingHeartRate"),
                        "values": hr.get("heartRateValues"),
                        "descriptors": hr.get("heartRateValueDescriptors"),
                    })
                spo2 = safe_get(f"/wellness-service/wellness/daily/spo2acclimation/{iso}") or {}
                if spo2.get("averageSpO2") is not None or spo2.get("spO2HourlyAverages"):
                    put(iso, "spo2", {
                        "avg": spo2.get("averageSpO2"), "latest": spo2.get("latestSpO2"),
                        "lowest": spo2.get("lowestSpO2"), "sleep_avg": spo2.get("avgSleepSpO2"),
                        "seven_day_avg": spo2.get("lastSevenDaysAvgSpO2"),
                        "hourly_avg": spo2.get("spO2HourlyAverages"),
                        "hourly_descriptors": spo2.get("spO2HourlyAveragesDescriptorList"),
                    })
                day += timedelta(days=1)

            for a, b in _chunks(first, last, 31):
                for bb in safe_get("/wellness-service/wellness/bodyBattery/reports/daily",
                                   {"startDate": a, "endDate": b}) or []:
                    put(bb.get("date"), "body_battery_intraday", {
                        "charged": bb.get("charged"), "drained": bb.get("drained"),
                        "values": bb.get("bodyBatteryValuesArray"),
                        "descriptors": bb.get("bodyBatteryValueDescriptorDTOList"),
                        "events": bb.get("bodyBatteryActivityEvent"),
                    })

        return dict(out)


class FakeSource:
    """Plausible, repeatable sample data so the server can be tested end to end without Garmin."""

    TYPES = [("running", "Morning Run"), ("cycling", "Evening Ride"),
             ("strength_training", "Strength"), ("swimming", "Pool Swim")]

    def __init__(self, detail_days: int = 30):
        self._detail_days = detail_days

    def fetch_activities(self, first: date, last: date) -> list[Activity]:
        out = []
        day = first
        while day <= last:
            rng = random.Random(f"act-{day}")
            if rng.random() < 0.7:
                kind, name = rng.choice(self.TYPES)
                started = datetime.combine(day, time(rng.randint(6, 19), rng.choice([0, 15, 30, 45])))
                duration = rng.randint(25, 90) * 60
                speed = {"running": 2.9, "cycling": 7.5, "swimming": 0.8}.get(kind)  # m/s
                act = Activity(
                    id=f"fake-{day.isoformat()}",
                    start_time=started.isoformat(timespec="seconds"),
                    activity_type=kind,
                    name=name,
                    duration_s=duration,
                    distance_m=round(duration * speed * rng.uniform(0.9, 1.1)) if speed else None,
                    avg_hr=rng.randint(118, 162),
                    calories=round(duration / 60 * rng.uniform(7, 12)),
                )
                act.raw = {k: v for k, v in act.__dict__.items() if k != "raw"} | {"source": "fake"}
                out.append(act)
            day += timedelta(days=1)
        return out

    def fetch_health(self, first: date, last: date) -> dict[str, DayHealth]:
        out = {}
        day = first
        while day <= last:
            rng = random.Random(f"health-{day}")
            sleep_s = rng.randint(6 * 3600, 8 * 3600 + 1800)
            out[day.isoformat()] = {
                "daily": {"steps": rng.randint(4000, 16000), "resting_hr": rng.randint(48, 58),
                          "active_calories": rng.randint(300, 1100), "source": "fake"},
                "sleep": {"duration_s": sleep_s, "deep_s": int(sleep_s * rng.uniform(0.12, 0.22)),
                          "light_s": int(sleep_s * 0.45), "awake_s": rng.randint(0, 1200),
                          "rem_s": int(sleep_s * rng.uniform(0.18, 0.25)), "score": rng.randint(60, 92),
                          "nap_s": rng.choice([0, 0, 1800]), "awake_count": rng.randint(0, 4),
                          "respiration_avg": rng.randint(13, 16),
                          "sleep_need": {"baseline_min": 480, "actual_min": 480, "feedback": "OPTIMAL"},
                          "next_sleep_need": {"baseline_min": 480, "actual_min": 500, "feedback": "INCREASED"},
                          "source": "fake"},
                "hrv": {"last_night_avg_ms": rng.randint(38, 72), "status": rng.choice(["BALANCED", "BALANCED", "UNBALANCED"]),
                        "source": "fake"},
                "body_battery": {"charged": rng.randint(30, 75), "drained": rng.randint(35, 80),
                                 "highest": rng.randint(70, 100), "lowest": rng.randint(5, 30), "source": "fake"},
                "stress": {"avg": rng.randint(20, 45), "max": rng.randint(60, 95), "source": "fake"},
                "daily_hr": {"resting_hr": rng.randint(48, 58), "min_hr": 45, "max_hr": rng.randint(140, 175),
                             "values": [[i * 120000, rng.randint(55, 120)] for i in range(20)], "source": "fake"},
                "spo2": {"avg": rng.randint(95, 99), "latest": rng.randint(95, 99), "lowest": rng.randint(88, 94),
                         "seven_day_avg": 97, "source": "fake"},
                "body_battery_intraday": {"charged": rng.randint(30, 75), "drained": rng.randint(35, 80),
                                          "values": [[i * 14400000, rng.randint(10, 95)] for i in range(6)],
                                          "events": [], "source": "fake"},
            }
            day += timedelta(days=1)
        return out


    def fetch_hr_zones(self) -> list:
        return [{"sport": "default", "maxHeartRateUsed": 190, "restingHeartRateUsed": 55,
                 "zone1Floor": 0, "zone2Floor": 120, "zone3Floor": 140, "zone4Floor": 160, "zone5Floor": 175}]

    def fetch_activity_enrichment(self, activity: Activity, include_fit: bool = True) -> dict:
        """Synthetic FIT-shaped enrichment, derived through the same summariser as real FIT."""
        rng = random.Random(f"fit-{activity.id}")
        duration = int(activity.duration_s or 1800)
        distance = activity.distance_m or 5000.0
        avg_hr = activity.avg_hr or 140
        is_run = "run" in activity.activity_type
        records, dist = [], 0.0
        for t in range(duration):
            speed = distance / duration * rng.uniform(0.9, 1.1)
            dist += speed if t else 0.0
            records.append({
                "t_offset_s": t, "heart_rate": max(60, int(avg_hr + rng.uniform(-12, 12))),
                "distance_m": round(dist, 1), "speed_mps": round(speed, 2),
                "cadence": int((160 if is_run else 85) / 2 + rng.uniform(-4, 4)) if is_run else rng.randint(75, 95),
                "power_w": rng.randint(180, 320), "temperature_c": rng.randint(24, 31),
                "altitude_m": round(10 + rng.uniform(-3, 3), 1), "has_gps": True,
            })
        laps = []
        done, t_done = 0.0, 0
        while done < distance:
            lap_dist = min(1000.0, distance - done)
            lap_t = int(duration * lap_dist / distance) if distance else 300
            laps.append({"total_distance": lap_dist, "total_timer_time": lap_t,
                         "total_elapsed_time": lap_t, "lap_trigger": "distance",
                         "avg_heart_rate": int(avg_hr), "max_heart_rate": int(avg_hr + 15),
                         "avg_cadence": int(160 / 2) if is_run else 85,
                         "avg_running_cadence": 160 if is_run else None,
                         "avg_power": 270, "total_calories": 70, "avg_temperature": 27})
            done += lap_dist
            t_done += lap_t
        events = []
        if duration > 1800:  # one synthetic mid-activity pause, like the real thing
            events = [{"t_offset_s": duration // 2, "event": "timer", "event_type": "stop_all"},
                      {"t_offset_s": duration // 2 + 60, "event": "timer", "event_type": "start"}]
        parsed = summarize_records(records, laps, events, activity_type=activity.activity_type) if include_fit else \
            {"laps": [], "km_splits": [], "samples_10s": [], "pauses": [], "quality": {}}
        payload = {"detail": {"summaryDTO": {"averageHR": activity.avg_hr}, "metadataDTO": {}},
                   "workouts": [], "session": {}, "fit_present": include_fit, "fit_error": None, **parsed}
        payload["quality"] = insights.activity_quality(activity.raw, parsed.get("quality"))
        return payload


def make_source(name: str, api_key: str = "", detail_days: int = 30) -> Source:
    if name == "fake":
        return FakeSource(detail_days)
    if name == "garmin":
        return GarminApiSource(api_key, detail_days=detail_days)
    raise SystemExit(f"GARMIN_SOURCE must be 'fake' or 'garmin', got {name!r}")
