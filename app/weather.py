"""Historical weather for an activity window, from the Open-Meteo archive (no key needed).

The watch only records temperature; humidity/dew-point/apparent temperature/wind need an
external source. Results are meant to be cached by the caller (activity_details.weather_json).
Open-Meteo's archive lags real time by a few days, so very recent activities may have no data.
"""

from datetime import datetime, timedelta

import httpx

ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
HOURLY = ["temperature_2m", "relativehumidity_2m", "dew_point_2m", "apparent_temperature",
          "wind_speed_10m", "precipitation"]


def _avg(values):
    vals = [v for v in values if isinstance(v, (int, float))]
    return round(sum(vals) / len(vals), 1) if vals else None


def parse_open_meteo(payload: dict, start: datetime, end: datetime) -> dict:
    """Aggregate hourly archive values over [start, end] (inclusive hours). Pure."""
    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []

    def series(name):
        return hourly.get(name) or []

    picked = [i for i, t in enumerate(times)
              if start.replace(minute=0, second=0) <= datetime.fromisoformat(t) <= end.replace(minute=0, second=0) + timedelta(hours=1)]
    if not picked:
        raise ValueError("open-meteo returned no hourly rows for the activity window")

    def vals(name):
        row = series(name)
        return [row[i] for i in picked if i < len(row)]

    def agg(name, fn):
        got = vals(name)
        return fn(got) if got else None

    return {
        "source": "open-meteo archive (ERA5)",
        "timezone": payload.get("timezone"),
        "window": {"start": start.isoformat(timespec="seconds"), "end": end.isoformat(timespec="seconds"),
                   "hours": len(picked)},
        "temperature_c": {"avg": _avg(vals("temperature_2m")), "min": agg("temperature_2m", min), "max": agg("temperature_2m", max)},
        "humidity_pct": {"avg": _avg(vals("relativehumidity_2m")), "min": agg("relativehumidity_2m", min), "max": agg("relativehumidity_2m", max)},
        "dew_point_c_avg": _avg(vals("dew_point_2m")),
        "apparent_c": {"avg": _avg(vals("apparent_temperature")), "max": agg("apparent_temperature", max)},
        "wind_kmh_max": agg("wind_speed_10m", max),
        "precipitation_mm_sum": round(sum(v for v in vals("precipitation") if isinstance(v, (int, float))), 1),
    }


def fetch_weather(lat: float, lon: float, start: datetime, end: datetime) -> dict:
    params = {
        "latitude": lat, "longitude": lon,
        "start_date": start.date().isoformat(), "end_date": end.date().isoformat(),
        "hourly": ",".join(HOURLY), "timezone": "auto",
    }
    r = httpx.get(ARCHIVE_URL, params=params, timeout=20)
    r.raise_for_status()
    return parse_open_meteo(r.json(), start, end)
