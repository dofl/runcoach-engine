# Garmin Connect (direct)

Part of the generic watch layer: see [WATCHES.md](WATCHES.md) for how Garmin and Apple Watch fit together.

RunCoach can talk to Garmin Connect directly, without Intervals.icu. The integration has two independent parts, both set up per runner under **Instellingen → Garmin Connect**.

| Part | What it does | How | Official? |
|---|---|---|---|
| 1. Read | Imports runs and other activities, including the original FIT file (1 Hz streams, watch laps, ground contact time), plus resting HR, steps, HRV (rMSSD), sleep, SpO2 and respiration | Garmin Connect **Personal API** with a personal API key | Yes, read-only |
| 2. Workout push | Uploads the next 7 days of planned runs as structured workouts (warm-up, repeats, pace or HR targets) and schedules them in the Garmin calendar. The watch picks them up on its next sync. | [`python-garminconnect`](https://github.com/cyberjunky/python-garminconnect), using a one-time login | No (unofficial) |

Use one part or both. Intervals.icu keeps working alongside, and when it imports the same activity, cross-source duplicates are skipped. When both the direct push and Intervals.icu are linked, only the direct push is used (one push connection per runner, see WATCHES.md).

Sleep and HRV that you correct in Garmin Connect are taken over at the next sync: a changed night in the synced period, a deleted night for the last 14 days and at most two at a time. When more nights are missing, the answer is treated as incomplete and nothing is removed. On a day with values read directly from Garmin, another source only fills the gaps.

## Install

```bash
pip install -r requirements-garmin.txt   # fitdecode + garminconnect (Python >= 3.12)
```

Without these packages the rest of the app runs as normal. The settings card shows that the workout push is unavailable.

## 1. Read: Personal API key

1. Open Garmin Connect → **Settings → Personal API key** (`https://connect.garmin.com/app/settings/personalApiToken`) and create a key. Choose an expiry: 30, 90, 180 or 365 days.
2. Paste it under Instellingen → Garmin Connect → *Gegevens ophalen* and click **Opslaan & testen**. RunCoach checks the key, then runs a first sync of 180 days of activities and wellness.

Details:
- The key is exchanged for a bearer token that lasts 24 hours (`POST /personalapitoken-service/personal-api/personal-api-key/token` with the header `Authorization: ApiKey <key>`). RunCoach caches that token in memory and renews it automatically.
- Later syncs run with the normal sync job: 45 days of activities and 14 days of wellness.
- For runs of 15 minutes or longer, the original FIT file is downloaded once (`/download-service/files/activity/{id}`, a ZIP) and decoded with `fitdecode` into the streams that `analyze_run_streams` expects. Watch laps are used to align steps with the plan.
- When the key expires or is revoked, the sync log shows an error and you paste a new key.

## 2. Workout push: Garmin login

Garmin has no official personal API for writing workouts, so this part uses the community library `garminconnect`:

1. Under *Trainingen naar je horloge*, enter your Garmin e-mail and password.
2. If your account has two-step verification, Garmin sends a code. Enter it in the field that appears; the login stays pending for 10 minutes (in memory of the web process only).
3. RunCoach stores **only the OAuth tokens** in `<data dir>/garmin/<athlete_id>/tokens.json` (directory mode 700, file mode 600). **The password is never stored.** The tokens refresh themselves; if they stop working, log in again.

Push behaviour:
- Runs on every plan recalculation (sync, weekly plan, changes made in the UI) and through **Nu naar horloge sturen**.
- Only planned workouts with steps in the next 7 days are pushed. Each workout is tracked by date and content hash in the `garmin_pushes` table, so:
  - an unchanged workout is skipped;
  - a changed workout is updated in place (same Garmin workout id, so its calendar entry stays);
  - a workout that disappeared from the plan is removed from the Garmin calendar and deleted.
- After a push RunCoach asks Garmin to send the scheduled workouts to the watch (best effort); otherwise the watch picks them up on its next sync.
- Workouts are named `RunCoach DD-MM <title>`. Past workouts are left alone in Garmin.
- While the watch is paused (dashboard button *Pauzeer horloge*) no workouts are pushed and the push is logged as `skipped`.
- Results are written to the sync log as component `watch_push`, the same component the Intervals.icu push uses. The header pill reads that log, so it shows the real state.

Risks of the unofficial part:
- Garmin can change its login flow at any time, and too many logins trigger rate limits (HTTP 429). RunCoach logs in only once and then reuses the tokens.
- Use it at your own risk. It is the same mechanism used by many open-source Garmin tools, but Garmin does not support it.

## Pace targets on the watch

Pace steps are sent as `pace.zone` targets in m/s, HR steps as heart-rate ranges in bpm, and open steps as `no.target`. Any Garmin watch that supports structured workouts shows them with target alerts.

## Import the account archive

Settings -> Importeren reads the ZIP from Garmin's "Export Your Data" page: every activity, without an API key.
Code: `integrations/garmin_archive.py`.

- Read: `DI-Connect-Fitness/*_summarizedActivities.json` (distance and elevation in cm, time in ms, start in epoch ms).
  With route history switched on, also the GPS tracks from the FIT files in `DI-Connect-Uploaded-Files/*.zip`
  (needs `fitdecode`). Those are linked by start time, because their file names don't contain the activity id.
- Also accepted: loose `summarizedActivities.json` files, a `.fit` file or a ZIP of `.fit` files.
- Known activities are never changed. Rows with an impossible distance, duration or date are skipped and counted; if
  that is most of the file, nothing is imported.
- Limits: 500 MB per upload, 32 MB per file inside, 4 GB unpacked, 50,000 entries per ZIP.
- Uploads are buffered on disk, in `TMPDIR` or `/tmp`: allow about 1.5 GB for the largest upload, and don't put it on a
  RAM disk. A reverse proxy may have a lower limit (nginx `client_max_body_size`, Cloudflare's plan limit).
