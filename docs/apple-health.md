# Apple Health (HealthKit) as a data source

fettle started life pulling Fitbit/Pixel data from Google's Health API. This branch adds
a second way in: **Apple Health**, for anyone wearing an Apple Watch. Both sources write
the same canonical data types into the same SQLite tables, so readiness, sleep analysis,
insights, goals, the coach, and the dashboard are completely source-blind. The two paths
can live side by side in one repo — and even in one database.

## Why push instead of pull

HealthKit has no cloud API. Health data lives on the iPhone (mirrored between the user's
own devices via encrypted iCloud), and only code running on the phone may read it. So
where the Google path *pulls* on a schedule, the Apple path *accepts pushes*:

```
Apple Watch ──(automatic)──▶ iPhone Health app (HealthKit)
                                   │
                     Health Auto Export app / companion app
                                   │  POST JSON over LAN or Tailscale
                                   ▼
                    backend  POST /api/ingest/apple-health
                                   │  maps to canonical data types
                                   ▼
                     SQLite ─▶ readiness / insights / coach / dashboard
```

## Setup

1. **Backend** — in `backend/.env`:

   ```env
   DATA_SOURCE=apple-health
   # optional shared secret; the phone must then send X-Api-Key
   # INGEST_TOKEN=some-long-random-string
   ```

   `DATA_SOURCE=apple-health` makes `/api/sync` recompute derived metrics instead of
   calling Google, and stops `/api/health` from nagging about OAuth tokens. No Google
   Cloud project, no credentials.json, no consent screen.

2. **Phone** — install [Health Auto Export](https://apps.apple.com/app/id1115567069)
   (App Store) and create a **REST API automation**:
   - URL: `http://<your-mac-hostname>.local:8400/api/ingest/apple-health`
     (or a Tailscale address to sync away from home)
   - Format: JSON, aggregation **Days** for most metrics.
   - Add a second automation for **Heart Rate with aggregation Minute** if you want
     intraday traces and per-workout HR zones — that's what the workout drill-down uses.
   - Enable the metrics you care about (see the mapping table below) plus Workouts.
   - If you set `INGEST_TOKEN`, add header `X-Api-Key: <token>`.

   Alternatively, write your own small SwiftUI companion app (HealthKit read permission
   + `HKObserverQuery` background delivery + the same POST). The endpoint doesn't care
   who's calling as long as the JSON shape matches.

3. **Verify** — the response tells you exactly what landed:

   ```json
   {"ok": true, "rows": {"steps": 35, "sleep-*": 245, "readiness": 34}, "ignored": ["mindful_minutes"]}
   ```

   `ignored` lists metric names the mapper doesn't know yet — add them to
   `METRIC_MAP` in `backend/app/apple_health.py` to teach fettle a new metric.

## Metric mapping

| Health Auto Export metric | fettle data type | Notes |
| --- | --- | --- |
| `step_count` | `steps` | |
| `walking_running_distance` | `distance` | mi/m → km |
| `flights_climbed` | `floors` | |
| `apple_exercise_time` | `active-minutes` **and** `active-zone-minutes` | see below |
| `active_energy` | `active-energy-burned` | kJ → kcal |
| `active_energy` + `basal_energy_burned` | `total-calories` | derived per day |
| `heart_rate` | `heart-rate` (daily avg + intraday) | minute aggregation → traces |
| `resting_heart_rate` | `daily-resting-heart-rate` | |
| `heart_rate_variability` | `daily-heart-rate-variability` (+ intraday) | SDNN, see below |
| `blood_oxygen_saturation` | `daily-oxygen-saturation` (+ intraday) | fraction → % |
| `respiratory_rate` | `daily-respiratory-rate` | |
| `vo2_max` | `daily-vo2-max` | |
| `apple_sleeping_wrist_temperature` | `daily-sleep-temperature-derivations` | see below |
| `weight_body_mass` | `weight` | lb → kg |
| `body_fat_percentage` | `body-fat` | fraction → % |
| `height` | `height` | m/in → cm |
| `sleep_analysis` | `sleep-duration/-rem/-deep/-light/-awake/-efficiency/-score` | Core → light |
| workouts | `workout_sessions` + `exercise-*` dailies | |

## Semantics that differ from the Fitbit source

- **HRV** — Apple reports SDNN, Fitbit reports RMSSD. Absolute numbers aren't comparable
  across sources, but readiness only compares you against your *own* rolling baseline,
  so the score behaves identically. Just don't A/B the raw ms values against a Fitbit.
- **Active Zone Minutes** — Apple has no per-zone AZM. Apple Exercise minutes (time at
  or above brisk-walk intensity) is the closest analog and feeds the same slot, which
  keeps readiness' training-load component alive. The Fitbit-specific `cardio-load`
  derivation (needs per-zone raw) stays empty on this source; per-workout zone minutes
  still work — they're computed from the intraday HR trace.
- **Wrist temperature** — Fitbit ships a ready-made nightly deviation from baseline;
  Apple ships an absolute reading. The ingester converts to a deviation against your
  trailing 28-day mean (needs ≥3 prior nights before it starts scoring), storing the
  absolute reading in the raw column so the baseline survives restarts.
- **Sleep stages** — Apple's Core stage maps to `sleep-light`. Nights are dated to the
  wake day, same convention as the Fitbit path.

## Running both sources in one repo

The integration is purely additive: a new module (`backend/app/apple_health.py`), one
router include, and a `DATA_SOURCE` switch. The Google sync engine is untouched, all
writes go through the same idempotent upserts keyed by `(data_type, day)`, and watermarks
land in the same `sync_state` table. A Fitbit-focused branch and a HealthKit-focused
branch merge cleanly because they only meet at the store — which neither needs to change.
