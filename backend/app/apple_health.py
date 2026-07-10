"""Apple Health (HealthKit) ingestion — the iPhone-side counterpart to sync.py.

HealthKit has no cloud API: the data lives on the phone, so instead of *pulling* like
the Google sync engine we accept *pushes*. The endpoint speaks the JSON emitted by the
"Health Auto Export" iOS app (REST API automation), and a custom companion app can send
the same shape:

    POST /api/ingest/apple-health
    {"data": {"metrics": [{"name": "step_count", "units": "count",
                           "data": [{"date": "2026-07-09 00:00:00 -0600", "qty": 8790}]}],
              "workouts": [{"name": "Outdoor Run", "start": "...", "end": "...", ...}]}}

Incoming points are mapped onto the SAME canonical data types the Google path stores,
so readiness, insights, sleep analysis, the coach, and the dashboard work unchanged no
matter which wearable fed the DB. Both sources can even coexist: upserts are keyed by
(data_type, day) / (data_type, ts), so the freshest push simply wins per day.

Semantics that differ from Fitbit (documented, deliberate):
  - HRV is Apple's SDNN, not Fitbit's RMSSD. Absolute values differ, but readiness only
    compares you against your own rolling baseline, so the score stays meaningful.
  - `active-zone-minutes` is fed from Apple Exercise minutes (Apple's closest analog:
    minutes at or above brisk-walk intensity). Fitbit's per-zone raw isn't available,
    so the Fitbit-specific `cardio-load` derivation stays empty on this source.
  - Wrist temperature arrives as an absolute reading; we convert it to a deviation from
    the trailing 28-day personal baseline so it matches the Fitbit series' meaning.
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone

from fastapi import APIRouter, Body, Header, HTTPException

from . import readiness, store
from .config import settings
from .sync import _sleep_scores

router = APIRouter()

TEMP_TYPE = "daily-sleep-temperature-derivations"
_BASELINE_DAYS = 28
_MIN_BASELINE_READINGS = 3
# A day needs at least this many points before we treat the stream as intraday detail;
# fewer just means the export was aggregated per-day (storing those would draw flat,
# misleading "traces" on the intraday charts).
_MIN_INTRADAY_POINTS = 3


# --- parsing helpers -----------------------------------------------------------

def _parse_dt(s: str | None) -> datetime | None:
    """Health Auto Export dates look like '2026-07-09 21:45:00 -0600'; also accept ISO."""
    if not s or not isinstance(s, str):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%d %H:%M %z"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _utc_z(dt: datetime) -> str:
    """UTC ISO with 'Z' — the exact format the Google path stores, so string-compared
    range queries (workout drill-down HR slicing) keep working."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _num(v) -> float | None:
    """A numeric value, whether plain or wrapped like {'qty': 7.4, 'units': 'km'}."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    if isinstance(v, dict):
        return _num(v.get("qty"))
    return None


def _point_value(p: dict) -> float | None:
    """The reading inside one metric data point (HAE uses qty; heart rate uses Avg)."""
    for key in ("qty", "Avg", "avg", "value"):
        if key in p:
            found = _num(p[key])
            if found is not None:
                return found
    return None


def _units_of(v, default: str = "") -> str:
    return v.get("units", default) if isinstance(v, dict) else default


# Unit normalization into the units the registry stores.
def _to_kcal(value: float, units: str) -> float:
    return value / 4.184 if units.lower() in ("kj", "kilojoules") else value


def _to_km(value: float, units: str) -> float:
    u = units.lower()
    if u in ("mi", "miles"):
        return value * 1.609344
    if u in ("m", "meters", "metres"):
        return value / 1000.0
    return value


def _to_kg(value: float, units: str) -> float:
    return value * 0.45359237 if units.lower() in ("lb", "lbs", "pounds") else value


def _to_celsius(value: float, units: str) -> float:
    return (value - 32.0) * 5.0 / 9.0 if "f" in units.lower() else value


def _to_cm(value: float, units: str) -> float:
    u = units.lower()
    if u in ("m", "meters", "metres"):
        return value * 100.0
    if u in ("in", "inch", "inches"):
        return value * 2.54
    return value


def _to_percent(value: float, units: str) -> float:
    # HealthKit stores SpO2/body-fat as a 0-1 fraction; some exports pass it through.
    return value * 100.0 if value <= 1.0 else value


# --- the metric map --------------------------------------------------------------

@dataclass(frozen=True)
class Mapping:
    """How one Health Auto Export metric lands in the canonical store."""

    daily: str                 # canonical daily data_type
    unit: str
    agg: str = "avg"           # 'sum' | 'avg' across a day's points
    intraday: str | None = None  # also store raw points under this type
    convert: object = None     # fn(value, units) -> value in the registry's unit


# HAE metric name -> canonical fettle type. Same names the Google registry uses, so
# every downstream consumer is source-blind.
METRIC_MAP: dict[str, Mapping] = {
    "step_count": Mapping("steps", "steps", "sum"),
    "walking_running_distance": Mapping("distance", "km", "sum", convert=_to_km),
    "flights_climbed": Mapping("floors", "floors", "sum"),
    # Apple Exercise minutes: fills both the literal active-minutes and the AZM slot
    # readiness' training-load component falls back to (see module docstring).
    "apple_exercise_time": Mapping("active-minutes", "min", "sum"),
    "active_energy": Mapping("active-energy-burned", "kcal", "sum", convert=_to_kcal),
    "heart_rate": Mapping("heart-rate", "bpm", "avg", intraday="heart-rate"),
    "resting_heart_rate": Mapping("daily-resting-heart-rate", "bpm"),
    "heart_rate_variability": Mapping("daily-heart-rate-variability", "ms",
                                      intraday="heart-rate-variability"),
    "blood_oxygen_saturation": Mapping("daily-oxygen-saturation", "%",
                                       intraday="oxygen-saturation", convert=_to_percent),
    "respiratory_rate": Mapping("daily-respiratory-rate", "brpm"),
    "vo2_max": Mapping("daily-vo2-max", "mL/kg/min"),
    "weight_body_mass": Mapping("weight", "kg", convert=_to_kg),
    "body_fat_percentage": Mapping("body-fat", "%", convert=_to_percent),
    "height": Mapping("height", "cm", convert=_to_cm),
}
# Handled by dedicated processors below, not the generic table.
_SPECIAL = {"sleep_analysis", "apple_sleeping_wrist_temperature", "basal_energy_burned"}


# --- generic metric ingestion -----------------------------------------------------

def _ingest_metric(m: Mapping, points: list[dict], units: str) -> dict[str, int]:
    """One HAE metric -> daily values (+ optional intraday points). Returns rows/type."""
    by_day: dict[str, list[float]] = defaultdict(list)
    intraday_pts: list[tuple[str, float, dict]] = []
    day_counts: dict[str, int] = defaultdict(int)

    for p in points:
        dt = _parse_dt(p.get("date"))
        v = _point_value(p)
        if dt is None or v is None:
            continue
        if m.convert:
            v = m.convert(v, _units_of(p, units))
        day = dt.date().isoformat()  # HAE dates carry the phone's local offset
        by_day[day].append(v)
        day_counts[day] += 1
        if m.intraday:
            intraday_pts.append((_utc_z(dt), v, p))

    rows: dict[str, int] = {}
    if by_day:
        day_values = {
            d: (sum(vs) if m.agg == "sum" else sum(vs) / len(vs))
            for d, vs in by_day.items()
        }
        rows[m.daily] = store.upsert_daily_values(m.daily, m.unit, day_values)
        store.set_watermark(m.daily, "daily", max(date.fromisoformat(d) for d in day_values))

    if m.intraday:
        detailed = [
            {m.intraday: {"sampleTime": {"physicalTime": ts}}, "value": v, **p}
            for ts, v, p in intraday_pts
            if day_counts[ts[:10]] >= _MIN_INTRADAY_POINTS
        ]
        if detailed:
            n = store.upsert_intraday(m.intraday, m.unit, detailed)
            if n:
                rows[f"{m.intraday} (intraday)"] = n
                store.set_watermark(m.intraday, "intraday",
                                    max(date.fromisoformat(d) for d in day_counts))
    return rows


# --- special processors ------------------------------------------------------------

def _stage(p: dict, *keys: str) -> float:
    for k in keys:
        v = _num(p.get(k))
        if v is not None:
            return v
    return 0.0


def _ingest_sleep(points: list[dict], units: str) -> int:
    """HAE sleep_analysis rows -> the derived sleep-* dailies, mirroring sync._sync_sleep.

    Apple's stage names map as Core->light, Deep->deep, REM->rem. The aggregate is built
    in seconds so _sleep_scores (shared with the Fitbit path) applies unchanged."""
    scale_s = 60.0 if units.lower().startswith("min") else 3600.0  # hr unless told minutes
    agg: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for p in points:
        # Fitbit dates a night to the wake day; sleepEnd's date matches that convention.
        end = _parse_dt(p.get("sleepEnd")) or _parse_dt(p.get("inBedEnd")) or _parse_dt(p.get("date"))
        if end is None:
            continue
        day = end.date().isoformat()
        rem = _stage(p, "rem") * scale_s
        deep = _stage(p, "deep") * scale_s
        light = _stage(p, "core", "light") * scale_s
        awake = _stage(p, "awake") * scale_s
        asleep = _stage(p, "asleep", "totalSleep") * scale_s or (rem + deep + light)
        if asleep <= 0:
            continue
        if light <= 0:
            light = max(asleep - rem - deep, 0.0)
        in_bed = _stage(p, "inBed") * scale_s or (asleep + awake)
        a = agg[day]
        a["sleep-duration"] += asleep
        a["sleep-rem"] += rem
        a["sleep-deep"] += deep
        a["sleep-light"] += light
        a["sleep-awake"] += awake
        a["_asleep"] += asleep
        a["_in_bed"] += in_bed
    if not agg:
        return 0
    H = 3600.0
    rows = 0
    for metric in ("sleep-duration", "sleep-rem", "sleep-deep", "sleep-light", "sleep-awake"):
        rows += store.upsert_daily_values(metric, "h", {d: agg[d][metric] / H for d in agg})
    eff = {d: agg[d]["_asleep"] / agg[d]["_in_bed"] * 100 for d in agg if agg[d]["_in_bed"] > 0}
    rows += store.upsert_daily_values("sleep-efficiency", "%", eff)
    rows += store.upsert_daily_values("sleep-score", "", _sleep_scores(agg, eff))
    store.set_watermark("sleep", "daily", max(date.fromisoformat(d) for d in agg))
    return rows


def _ingest_wrist_temp(points: list[dict], units: str) -> int:
    """Absolute sleeping-wrist temperature -> nightly deviation from the trailing
    28-day personal baseline, matching what the Fitbit series means. The absolute
    reading is kept in the raw column so future ingests can extend the baseline."""
    absolutes: dict[str, float] = {}
    for p in points:
        dt = _parse_dt(p.get("date"))
        v = _point_value(p)
        if dt is None or v is None:
            continue
        absolutes[dt.date().isoformat()] = _to_celsius(v, _units_of(p, units))
    if not absolutes:
        return 0

    history = dict(absolutes)
    for r in store.query_daily_raw(TEMP_TYPE):
        raw = json.loads(r["raw"])
        if "absolute" in raw and r["day"] not in history:
            history[r["day"]] = raw["absolute"]

    day_values: dict[str, float | None] = {}
    raws: dict[str, dict] = {}
    for day, abs_v in absolutes.items():
        d = date.fromisoformat(day)
        base = [v for ds, v in history.items()
                if 0 < (d - date.fromisoformat(ds)).days <= _BASELINE_DAYS]
        day_values[day] = (abs_v - sum(base) / len(base)
                           if len(base) >= _MIN_BASELINE_READINGS else None)
        raws[day] = {"absolute": round(abs_v, 3)}
    n = store.upsert_daily_values(TEMP_TYPE, "°C", day_values, raws=raws)
    store.set_watermark(TEMP_TYPE, "daily", max(date.fromisoformat(d) for d in absolutes))
    return n


def _ingest_workouts(workouts: list[dict]) -> tuple[int, int]:
    """HKWorkouts -> workout_sessions rows + the exercise-* dailies, mirroring
    sync._sync_exercise. Returns (session_rows, daily_rows)."""
    num = lambda v: _num(v)  # noqa: E731
    sessions: list[dict] = []
    agg: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for w in workouts:
        start = _parse_dt(w.get("start"))
        if start is None:
            continue
        end = _parse_dt(w.get("end"))
        day = start.date().isoformat()
        duration_min = ((end - start).total_seconds() / 60.0) if end else None

        cal = None
        for key in ("activeEnergyBurned", "activeEnergy", "totalEnergyBurned"):
            if key in w:
                v = num(w[key])
                if v is not None:
                    cal = _to_kcal(v, _units_of(w[key], "kcal"))
                    break
        dist = num(w.get("distance"))
        if dist is not None:
            dist = _to_km(dist, _units_of(w.get("distance"), "km"))
        avg_hr = next((num(w[k]) for k in ("avgHeartRate", "heartRateAvg", "averageHeartRate")
                       if k in w and num(w[k]) is not None), None)
        steps = num(w.get("stepCount") or w.get("steps"))

        a = agg[day]
        a["exercise-minutes"] += duration_min or 0.0
        a["exercise-count"] += 1
        a["exercise-calories"] += cal or 0.0
        a["exercise-distance"] += dist or 0.0

        sessions.append({
            "id": w.get("id") or f"apple/{_utc_z(start)}/{w.get('name', 'workout')}",
            "day": day,
            "start_ts": _utc_z(start),
            "start_local": start.replace(tzinfo=None).isoformat(),
            "end_ts": _utc_z(end) if end else None,
            "activity": w.get("name") or "Workout",
            "duration_min": round(duration_min, 1) if duration_min else None,
            "calories": round(cal, 1) if cal is not None else None,
            "distance_km": round(dist, 3) if dist else None,
            "steps": int(steps) if steps else None,
            "avg_hr": avg_hr,
            "azm": None,  # Fitbit-only concept; zones come from the HR trace instead
            "raw": json.dumps(w),
        })

    session_rows = store.upsert_workouts(sessions)
    daily_rows = 0
    for metric, unit in (
        ("exercise-minutes", "min"), ("exercise-count", "sessions"),
        ("exercise-distance", "km"), ("exercise-calories", "kcal"),
    ):
        daily_rows += store.upsert_daily_values(metric, unit, {d: agg[d][metric] for d in agg})
    if agg:
        store.set_watermark("exercise", "daily", max(date.fromisoformat(d) for d in agg))
    return session_rows, daily_rows


def _derive_total_calories(metrics: dict[str, tuple[list[dict], str]]) -> int:
    """total-calories = active + basal, for days where the payload carries both."""
    def day_sums(name: str) -> dict[str, float]:
        out: dict[str, float] = defaultdict(float)
        points, units = metrics.get(name, ([], ""))
        for p in points:
            dt, v = _parse_dt(p.get("date")), _point_value(p)
            if dt is not None and v is not None:
                out[dt.date().isoformat()] += _to_kcal(v, _units_of(p, units))
        return out

    active, basal = day_sums("active_energy"), day_sums("basal_energy_burned")
    both = {d: active[d] + basal[d] for d in active.keys() & basal.keys()}
    if not both:
        return 0
    n = store.upsert_daily_values("total-calories", "kcal", both)
    store.set_watermark("total-calories", "daily", max(date.fromisoformat(d) for d in both))
    return n


# --- endpoint -----------------------------------------------------------------------

def refresh_derived() -> dict:
    """Recompute what a Google-mode /api/sync would have refreshed (readiness)."""
    rows = readiness.recompute()
    return {"ok": True, "total_rows": rows,
            "results": [{"data_type": "readiness", "daily_rows": rows,
                         "intraday_rows": 0, "error": None}]}


@router.post("/api/ingest/apple-health")
def ingest(payload: dict = Body(...), x_api_key: str | None = Header(default=None)) -> dict:
    """Accept a Health Auto Export (or companion-app) push and store it canonically."""
    if settings.ingest_token and x_api_key != settings.ingest_token:
        raise HTTPException(401, "Bad or missing X-Api-Key.")
    data = payload.get("data") or payload
    raw_metrics = data.get("metrics") or []
    raw_workouts = data.get("workouts") or []
    if not isinstance(raw_metrics, list) or not isinstance(raw_workouts, list):
        raise HTTPException(400, "Expected {'data': {'metrics': [...], 'workouts': [...]}}.")

    store.init_db()
    metrics: dict[str, tuple[list[dict], str]] = {}
    for m in raw_metrics:
        name = (m.get("name") or "").lower()
        if name:
            metrics[name] = (m.get("data") or [], m.get("units") or "")

    rows: dict[str, int] = {}
    ignored: list[str] = []
    for name, (points, units) in metrics.items():
        mapping = METRIC_MAP.get(name)
        if mapping:
            for k, n in _ingest_metric(mapping, points, units).items():
                rows[k] = rows.get(k, 0) + n
            # Apple Exercise minutes also stand in for AZM (readiness' load fallback).
            if name == "apple_exercise_time":
                azm = Mapping("active-zone-minutes", "min", "sum")
                for k, n in _ingest_metric(azm, points, units).items():
                    rows[k] = rows.get(k, 0) + n
        elif name == "sleep_analysis":
            rows["sleep-*"] = _ingest_sleep(points, units)
        elif name == "apple_sleeping_wrist_temperature":
            rows[TEMP_TYPE] = _ingest_wrist_temp(points, units)
        elif name in _SPECIAL:
            pass  # basal: consumed by the total-calories derivation below
        else:
            ignored.append(name)

    total_cal = _derive_total_calories(metrics)
    if total_cal:
        rows["total-calories"] = total_cal

    workout_rows, exercise_rows = _ingest_workouts(raw_workouts)
    if workout_rows:
        rows["workout-sessions"] = workout_rows
        rows["exercise-*"] = exercise_rows

    # Readiness reads the freshly-stored dailies, so recompute it last — same order
    # as the Google sync engine.
    rows["readiness"] = readiness.recompute()

    return {"ok": True, "rows": rows, "total_rows": sum(rows.values()), "ignored": ignored}
