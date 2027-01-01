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
      routing/local_planner.py  routing/     routing/exporters.py
      (loop search, scoring)    joint.py     ├── GpxExporter   (universal, always on)
                │               turns.py     ├── TcxExporter   (Garmin / WorkOutDoors)
                ▼               geometry.py  ├── GarminCourseExporter (optional)
      routing/osm_area.py                    └── RunGoExporter (optional, opt-in)
      (cached OpenStreetMap extract)
```

### Module Breakdown
- **`routing/models.py`** — Domain dataclasses (`StartLocation`, `GeneratedRoute`, `RouteExportResult`) and the `RouteExporter` protocol.
- **`routing/geometry.py`** — Pure spherical geometry, Google Polyline5 codec, resampling, track similarity, and U-turn / dead-end detour detection.
- **`routing/osm_area.py`** — Downloads and caches the OpenStreetMap extract around the start (Overpass API).
- **`routing/local_planner.py`** — Street graph, cost per street, turn-aware path search, loop generation and 0–100 scoring.
- **`routing/map_tiles.py`** — Background map images for the browser, fetched and cached by this server.
- **`routing/turns.py`** — Turn-by-turn cues with chicane smoothing.
- **`routing/exporters.py`** — Pluggable `RouteExporter` implementations:
  - **`GpxExporter`** (`key="gpx"`) — Universal GPX 1.1 with trackpoints, elevation, and turn waypoints. Always enabled for every athlete.
  - **`TcxExporter`** (`key="tcx"`) — Garmin TCX Course with embedded `<CoursePoint>` turn-by-turn cues (`Left`/`Right` + street notes). Always enabled; works directly with Garmin Connect and Apple Watch apps such as WorkOutDoors.
  - **`RunGoExporter`** (`key="rungo"`) — **Strictly optional** Parse REST exporter for [RunGo](https://rungoapp.com), useful for Apple Watch / iPhone runners who want spoken turn-by-turn navigation via AirPods. Only active when server credentials are configured **and** the individual athlete opts in under *Instellingen → Horloge*.
  - **`GarminCourseExporter`** (`key="garmin"`) — **Optional** Garmin Connect Course exporter for Garmin watch athletes (`watch_platform == "garmin"`). Uploads the route as a native Garmin running course (`activityTypePk=1`, private, turn detection enabled) and queues it for device sync with one request (a `warning` in the action log when that request fails; whether the watch fetched it cannot be checked). Course names are `RC <dd-mm> <km> km <area>`: a named park or wood with a fair part of the route, else the neighbourhood halfway or at the start, else the compass direction (`routing/area_names.py`; the area name is at most 15 characters). With cleanup on, pushing also removes older app-named courses of the same date that no route uses (not Garmin favourites); automatically enabled once `requirements-garmin.txt` is installed and the athlete completes the one-time login under *Instellingen → Garmin Connect*.
    - **Coming routes (`route_push_days`, default 14):** with automatic route push on, the evening job puts the routes of the planned runs of the coming 7, 14 or 21 days (or only tomorrow) on Garmin Connect and in RunGo. With clean-up on (`garmin_cleanup_old_courses`, `rungo_cleanup_old_routes`) the app's own courses and routes that are no longer needed are deleted. A paused athlete gets nothing sent automatically.
    - **Cleanup (`garmin_cleanup_old_courses`, `rungo_cleanup_old_routes`, default `False`):** opt-in, set per athlete under *Instellingen → Horloge*. A replaced or cancelled route of the same day that the app sent is removed either way (not favourites, not while paused). Off: nothing else is deleted. On, with automatic push and not paused: the app deletes courses that are no longer needed, only when a stored route has the course id or the name has an app format (`RC <dd-mm> <km> km …`, or the older `RC <Ma…Zo> <km> km …`). Kept: favourites (app and Garmin), today's course, the chosen course of every later day that still has a planned run, and the course just sent. A course sent by hand for a day without a planned run is removed at the next cleanup. Without automatic push only replaced courses of the same day are removed.
    - **Shared Garmin account:** stored courses of a runner who has cleanup off or is paused are never deleted by another runner's cleanup. While such a course is on the account, only courses stored for the runner themself are removed, not ones recognised by name alone. The app can only see that an account is shared through such a stored course.
- **`routing/joint.py`** — Joint Run ("Samenloopdag") branch-out route matcher & stitcher. When two athletes schedule a Joint Run on the same date (via Planning, Dashboard day sheet, CLI `joint`, or AI Coach/Telegram), `RouteService.generate_for_workout()` automatically generates paired route options: the shorter runner gets the clean shared loop (`role="shared_only"`, with split pin & dashed cooldown tail), while the longer runner runs the **exact same shared prefix** up to the pace-weighted, intersection-snapped split point where their partner begins cooling down and immediately **branches off** onto a fresh, countryside-first, spur-healed solo extension arc back home (`mode="branch"`, little overlap with the shared piece, never passing home twice, purple split pin, and protected split cue in GPX/TCX). Falls back to figure-8 only if no clean branch arc exists. Combined routes are audited end-to-end for geometry/spurs and ranked by pair quality; selecting option 1/2/3 on either athlete's screen automatically mirrors the selection to the linked partner route.
- **`routing/service.py`** — `RouteService`: start-location & preset resolution, multi-candidate loop generation (including synchronized Joint Run branch-out generation), SQLite persistence (`workout_routes`), exporter selection, idempotent push, and automatic cleanup of superseded non-favorite cloud routes.

---

## 2. How Routes Are Calculated

All calculation happens on this machine; no routing server is used.

- **Map data:** one rounded box is downloaded from the Overpass API (`RUNCOACH_OVERPASS_URL`) and cached in `<data>/osm` for 90 days. The exact start point is not sent. An expired map, or one saved without traffic lights, is downloaded again; the old copy stays in use when that fails. Distances over 12.5 km use a larger box, up to 43 km.
- **Preference** (`Settings → Voorkeur voor routes`): **Groen**, **Gemengd** (default) or **Verhard en verlicht**.
- **Variety** (`Settings → Afwisseling`, per athlete): **Normaal** (default) lets the best route return more often; **Veel** avoids streets used in the last 21 days more strongly and wants more different suggestions.
- **Street cost:** surroundings (woods, parks, water, country lanes), traffic, surface, lighting after sunset, turns, traffic lights, and streets used in the last 21 days. Tempo workouts get fewer turns and more paved surface.
- **Nature area at the start:** with **Groen** and a start in or next to a forest, heath or nature reserve of at least 1 km², most loops are searched inside that area. The score puts nature above farmland.
- **Daylight** (`Settings → Daglicht / donker`, per athlete): **Automatisch** (default, preset from the usual running hour), **Altijd overdag**, or **Altijd in het donker**. The route box still lets you override **Overdag** / **In het donker** per workout. In the dark, unlit paths are avoided.
- **History (opt-in):** GPS tracks of past runs from Garmin (Personal API key) or, without Garmin, Intervals.icu are stored in `run_tracks`, and can be wiped in Settings.
- **Score (0–100):** distance (ideal 0–5% over target), green compared with the best this area offers, turns (also short jogs and zigzags), traffic lights, repeated or parallel stretches, built-up areas, busy roads, industrial areas, motorway noise, recently used streets, and unlit streets after sunset. The best loop comes first, followed by two alternatives. Alternatives should overlap less than 50% and score close to the best; those demands drop step by step (`Variety.steps`) until there are 3 options. A route with a U-turn, sharp reversal or dead-end detour (`detect_spurs_and_reversals`) is the last resort. Only an area with very few streets can still give fewer.
- **Map images:** the browser loads tiles from `/tiles/{z}/{x}/{y}.png` (login required). This server fetches them from `RUNCOACH_TILE_URL` and caches them according to the [tile usage policy](https://operations.osmfoundation.org/policies/tiles/), up to 200 MB. The map therefore also works in browsers that send no Referer, and the tile server doesn't see the runner's IP address.
- **Elevation:** see below. When the heights can't be downloaded, routes are still planned, with `elevation_gain_m` 0.

### What leaves this machine

| Service | What it receives | When |
| :--- | :--- | :--- |
| Overpass API | A box rounded to 0.05°, never the start point | First route in an area, then at most every 90 days |
| Terrain Tiles (AWS) | The name of a 1x1 degree tile | Once per tile |
| Tile server | The map images being viewed, and this server's public address as Referer | Not in the cache |
| Nominatim | A place someone searches for, or a picked / current location to look up its name | Only on that action |

GPS history and generated routes are not sent to any of these services.

### Elevation (`routing/elevation.py`)

- **Source:** the public [Terrain Tiles](https://registry.opendata.aws/terrain-tiles/) dataset on AWS (skadi/HGT, 1 arc second, whole metres). One file of 2-8 MB per 1x1 degree is downloaded once and kept in `<data>/elevation`. A request only names that tile, never the start point. After a failed download the tile is not requested again for 15 minutes.
- **Noise:** the data is a surface model, so trees and buildings look like hills. Heights are averaged over a window of ~200 m, and ups and downs under 3 m are not counted. Checked against the Dutch AHN lidar terrain model on ~10 km loops (median gain, AHN / this method / raw tile data): Utrecht 17 / 18 / 130 m, wooded Heuvelrug 71 / 75 / 177 m, Valkenburg 164 / 144 / 225 m. So steep, short climbs come out somewhat low.
- **Street cost:** every climbed metre above a 3% grade adds cost in that direction only, and counts more on steeper streets. Tempo workouts avoid hills clearly, easy runs mildly, long runs lightly. In Utrecht 2% of the street length is affected.
- **Score:** a penalty for gain above 4 m/km and for the steepest 100 m above 4%: at most 30 points for tempo, 8 for easy, 4 for long runs. Metrics: `climb_m`, `climb_per_km`, `max_grade_pct`.
- **Track:** `Ele` is the cleaned profile, so the sum of its rises matches `elevation_gain_m` in exports as well.
- **Limits:** bridges and tunnels follow the ground, and the sea floor counts as height right next to the coast.
- **Attribution** (required by some sources, see the [full list](https://github.com/tilezen/joerd/blob/master/docs/attribution.md)): Terrain Tiles by Mapzen, a Linux Foundation project. SRTM and GMTED2010 data courtesy of the U.S. Geological Survey; ETOPO1 by U.S. National Oceanic and Atmospheric Administration; Europe terrain data produced using Copernicus data and information funded by the European Union - EU-DEM layers; Austria (c) offene Daten Österreichs - DGM; Norway (c) Kartverket; United Kingdom (c) Environment Agency copyright and/or database right 2015. Outside Europe, check the full list.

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

Routing works **out of the box with zero API keys** using OpenStreetMap data, GPX/TCX exports and self-hosted Leaflet (`/static/leaflet.js`). Optional environment variables in `config/env` (`chmod 600`):

```env
# Optional: another Overpass API server for the map data
# RUNCOACH_OVERPASS_URL=https://overpass-api.de/api/interpreter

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
