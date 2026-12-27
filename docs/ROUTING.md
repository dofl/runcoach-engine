# Automated Running Routes & Pluggable Exporters (`routing/`)

RunCoach includes a standalone, transport-agnostic **Routing Service** (`routing/`) that generates smooth, low-traffic running loops matched to each planned workout and exposes them through a clean REST API, interactive OpenStreetMap/Leaflet previews, and pluggable exporters.

---

## 1. Architecture & Layering

`routing/` follows the same modular service pattern as `coach/` and `integrations/watch_providers.py`:

```
web/routes/routes_api.py   cli.py   bot/telegram_coach.py
             │               │               │
             └───────────────┼───────────────┘
                             ▼
                routing/service.py (RouteService)
                ┌────────────┼────────────┐
                ▼            ▼            ▼
      routing/valhalla.py  routing/     routing/exporters.py
      (OSM Loop Generator) scoring.py   ├── GpxExporter   (universal, always on)
                │          geometry.py  ├── TcxExporter   (Garmin / WorkOutDoors)
                ▼                       └── RunGoExporter (optional, opt-in)
      Valhalla API (FOSSGIS
      or self-hosted Docker)
```

### Module Breakdown
- **`routing/models.py`** — Domain dataclasses (`StartLocation`, `GeneratedRoute`, `RouteExportResult`) and the `RouteExporter` protocol.
- **`routing/geometry.py`** — Pure spherical geometry, Google Polyline5/6 codecs, resampling, backtrack/spur detection, and loop convexity (isoperimetric quotient).
- **`routing/scoring.py`** — 0–100 multi-factor quality scorer and dense turn-cluster (zigzag) detector.
- **`routing/valhalla.py`** — `ValhallaRouter` adapter (defaults to public FOSSGIS Valhalla, configurable via `RUNCOACH_VALHALLA_URL` for self-hosting), road-attribute auditing (`/trace_attributes`), batched elevation lookup (`/height`), and turn-by-turn cue builder with chicane smoothing.
- **`routing/exporters.py`** — Pluggable `RouteExporter` implementations:
  - **`GpxExporter`** (`key="gpx"`) — Universal GPX 1.1 with trackpoints, elevation, and turn waypoints. Always enabled for every athlete.
  - **`TcxExporter`** (`key="tcx"`) — Garmin TCX Course with embedded `<CoursePoint>` turn-by-turn cues (`Left`/`Right` + street notes). Always enabled; works directly with Garmin Connect and Apple Watch apps such as WorkOutDoors.
  - **`RunGoExporter`** (`key="rungo"`) — **Strictly optional** Parse REST exporter for [RunGo](https://rungoapp.com), useful for Apple Watch / iPhone runners who want spoken turn-by-turn navigation via AirPods. Only active when server credentials are configured **and** the individual athlete opts in under *Instellingen → Automatische Hardlooproutes*.
  - **`GarminCourseExporter`** (`key="garmin"`) — **Optional** Garmin Connect Course exporter for Garmin watch athletes (`watch_platform == "garmin"`). Uploads the route as a native Garmin running course (`activityTypePk=1`, private, turn detection enabled) and queues it for device sync; automatically enabled once `requirements-garmin.txt` is installed and the athlete completes the one-time login under *Instellingen → Garmin Connect*.
    - **Opt-in past-course cleanup (`garmin_cleanup_old_courses`, default `False`):** Disabled by default so existing users never unexpectedly lose courses. When explicitly enabled per athlete under *Instellingen → Automatische Hardlooproutes*, pushing a new Garmin course also removes older **non-favorite RunCoach-created courses** from past dates (`scheduled_date < today`) tracked in `workout_routes`. Manually created Garmin Connect courses, favorited routes, today's route, and future routes are **never** touched.
- **`routing/joint.py`** — Joint Run ("Samenloopdag") branch-out route matcher & stitcher. When two athletes schedule a Joint Run on the same date, `RouteService.generate_for_workout()` automatically generates paired route options: the shorter runner gets the clean shared loop (`role="shared_only"`), while the longer runner runs the **exact same shared prefix** up to the split point where their partner begins cooling down (~600–700 m before home) and immediately **branches off** onto a fresh, non-overlapping solo extension arc back home (`mode="branch"`, `0%` overlap with the shared piece, never passing home twice, with a purple split pin on the two-color map and a clear turn cue at the split). Falls back to figure-8 only if no clean branch arc exists. Selecting option 1/2/3 on either athlete's screen automatically mirrors the selection to the linked partner route.
- **`routing/service.py`** — `RouteService`: start-location & preset resolution, multi-candidate loop generation (including synchronized Joint Run figure-8 generation), SQLite persistence (`workout_routes`), exporter selection, idempotent push, and automatic cleanup of superseded non-favorite cloud routes.

---

## 2. Route Quality Model (0–100 Score)

Every generation request starts with a fast 16-sector 360° Valhalla `/locate` **buitengebied radar** scan that discovers verified, non-dead-end rural roads (`unclassified`, `cycleway`, `track`, low OSM edge density, excluding `deadend=True` and `culdesac`), routes diverse rural waypoint pairs with loop-tangent headings and high `maneuver_penalty`, automatically detects and **prunes mid-route dead-end spurs** (slicing out out-and-back lollipops and re-routing the clean loop body), audits OSM road classes & graph road density (`edge.density`) via `trace_attributes`, deduplicates the top 3 options by core track similarity (`< 55%` shared path), and ranks candidates on five weighted dimensions:

| Dimension | Weight | Design Rule |
| :--- | :---: | :--- |
| **Distance Accuracy** | 28 pt | **Asymmetric bias:** ideal band is **`+0.5%` to `+5.5%`** above planned distance (slightly longer is preferred over cutting a workout short); `< 0%` is penalized steeply. |
| **Loop Cleanliness** | 22 pt | Strictly prioritizes spur-free loops: penalizes mid-route backtracking/spurs (`mid_overlap_m > 75 m`, ignoring the normal `<= 275 m` home-street stem), sharp reversals (`>= 146°` multi-scale geometric check, `>= 152°` turn reversal), explicit U-turns (`-20 pt`), hairpins, and residential zigzag clusters (`-5 pt`). |
| **Buitengebied, Safety & Surface** | 30 pt | Strongly rewards rural country roads (`unclassified`), dedicated cycleways/forest tracks, and low OSM graph density (`edge.density <= 5.6`) while penalizing dense residential neighborhoods (`residential_pct > 26%`, `avg_density > 6.2`) and busy `primary`/`secondary`/`trunk` roads (`-2.8 pt/%`). Fast sessions require `>= 94%` paved surfaces; easy/long runs allow scenic hardened/forest trails. |
| **Smoothness & Flow** | 15 pt | Targets flowing low-turn loops (`<= 2.7` turns/km, `<= 2.4` for fast sessions), penalizes rapid `< 140 m` short turns and `< 220 m` side-street jogs, and rewards healthy loop roundness. Straight-ahead bends (`< 20°`) and split road-crossing chicanes (`< 75 m`) are automatically filtered/smoothed. |
| **Novelty** | 5 pt | Gently varies compass direction across good rural sectors relative to recent runs. |

---

## 3. REST API (`web/routes/routes_api.py`)

All endpoints require an authenticated session and enforce per-athlete access control (`can_access_athlete`) plus global CSRF `Origin`/`Referer` checks on `POST`.

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `GET` | `/api/athletes/<athlete_id>/routes/exporters` | Lists active exporters for this athlete (`gpx`, `tcx`, plus `rungo` only when configured & opted in). |
| `GET` | `/api/athletes/<athlete_id>/routes/<YYYY-MM-DD>` | Returns stored route candidates, quality metrics, coordinates, and turn cues. |
| `GET` | `/api/athletes/<athlete_id>/routes/<YYYY-MM-DD>/route.gpx` | Downloads GPX 1.1 file (`?route_id=...` optional). |
| `GET` | `/api/athletes/<athlete_id>/routes/<YYYY-MM-DD>/route.tcx` | Downloads Garmin Course TCX file with embedded `<CoursePoint>` cues. |
| `POST` | `/api/routes/generate` | Generates & persists 3 scored loops (`{athlete_id, date, preset?, preferred_bearing?, distance_m?}`). |
| `POST` | `/api/routes/select` | Marks a candidate route as selected (`{athlete_id, date, route_id}`). |
| `POST` | `/api/routes/favorite` | Toggles favorite protection (`{athlete_id, date, route_id}`). |
| `POST` | `/api/routes/push` | Pushes selected route to a push-capable exporter (`{athlete_id, date, exporter: "rungo", route_id?}`). |

---

## 4. Configuration (Optional)

Routing works **out of the box with zero API keys** using public OSM Valhalla + GPX/TCX exports and self-hosted Leaflet (`/static/leaflet.js`). Optional environment variables in `config/env` (`chmod 600`):

```env
# Optional: point to a self-hosted Valhalla instance instead of public FOSSGIS
# RUNCOACH_VALHALLA_URL=http://127.0.0.1:8002

# Optional: enable RunGo push exporter (per-athlete opt-in in Settings; ideal for Apple Watch voice nav)
# Default account (fallback) and/or independent per-athlete accounts:
# RUNCOACH_RUNGO_EMAIL=you@example.com
# RUNCOACH_RUNGO_PASSWORD=your-rungo-password
# RUNCOACH_RUNGO_EMAIL_RUNNER_A=runner_a@example.com
# RUNCOACH_RUNGO_PASSWORD_RUNNER_A=runner-a-password
# RUNCOACH_RUNGO_EMAIL_RUNNER_B=runner_b@example.com
# RUNCOACH_RUNGO_PASSWORD_RUNNER_B=runner-b-password
```

### CLI Usage
```bash
# Generate 3 scored loops for the next planned workout
python3 cli.py route runner_a

# Generate for a specific date and push to RunGo (when opted in)
python3 cli.py route runner_a 2026-12-28 --push
```

### Adding a New Exporter
Implement the `RouteExporter` protocol in `routing/exporters.py` (e.g. a Garmin Connect Course uploader, Komoot, or Footpath adapter) and register it in `RouteService.__init__`. Neither the routing engine nor the Web Blueprint needs to change.
