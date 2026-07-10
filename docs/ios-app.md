# FettleSync — the native iOS companion app

A small SwiftUI app that reads HealthKit directly and pushes to fettle's
`POST /api/ingest/apple-health` endpoint — same payload shape as Health Auto
Export, so the backend doesn't know or care which one is talking. It replaces
the third-party app entirely: free, full history access, background sync.

```
Apple Watch ─▶ iPhone HealthKit ─▶ FettleSync ─▶ POST /api/ingest/apple-health ─▶ dashboard
```

## What it does

- **Connect Apple Health** — requests read access to the ~17 types fettle maps
  (activity, heart, vitals, sleep stages, wrist temperature, body, workouts).
- **Backfill last 90 days** — one tap; daily statistics for everything, nightly
  sleep with stages, workouts, plus minute-level heart rate for the last week.
  This is what makes readiness meaningful immediately (28-day baselines).
- **Sync now** — pushes the last 3 days; run it any time.
- **Auto-sync** — HealthKit observer queries + background delivery: when the
  watch syncs new samples, iOS wakes the app (at most hourly per type) and it
  pushes a 2-day window. Idempotent upserts make overlaps harmless.

## Building it (first time)

1. Install **Xcode** from the Mac App Store and launch it once (it installs the
   iOS platform on first run).
2. The project file is generated, not committed:
   ```bash
   brew install xcodegen        # once
   cd ios && xcodegen generate  # creates FettleSync.xcodeproj
   open FettleSync.xcodeproj
   ```
3. In Xcode: select the **FettleSync** target → **Signing & Capabilities** →
   set **Team** to your Apple ID (Xcode → Settings → Accounts → add your
   Apple ID; a free account works).
4. Plug in your iPhone, pick it as the run destination, hit **Run**.
   - First run: on the phone, trust the developer profile under
     Settings → General → VPN & Device Management.
   - Free-account caveat: the app signature expires every **7 days** — just hit
     Run again to reinstall. A paid developer account ($99/yr) removes this.
5. In the app: check the backend URL (defaults to `http://sonus-mb-pro.local:8400`),
   tap **Connect Apple Health** (allow all categories), then **Backfill last
   90 days**. Flip on **Auto-sync**.

## Notes

- The backend must be reachable from the phone (same Wi-Fi, Mac awake, uvicorn
  bound to `--host ::`). Tailscale on both devices makes it work from anywhere.
- HTTP to the local network is allowed via `NSAllowsLocalNetworking`; iOS will
  ask once for Local Network permission.
- If the backend sets `INGEST_TOKEN`, put the same value in the app's API key
  field.
- Payload/metric mapping is documented in [apple-health.md](apple-health.md) —
  FettleSync intentionally emits the identical format.
