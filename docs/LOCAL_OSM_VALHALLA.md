# Self-Hosting Local OSM / Valhalla Routing (`LOCAL_OSM_VALHALLA.md`)

RunCoach works out of the box with the public OpenStreetMap Valhalla API (`https://valhalla1.openstreetmap.de`) with zero setup or API keys. However, if you run RunCoach on a home server, mini-PC, NAS, Raspberry Pi 5, or VPS, **self-hosting your own local Valhalla instance** unlocks dramatically faster generation, higher route quality, zero rate limits, and optional forest/water/street-lighting scoring — while automatically falling back to public Valhalla whenever you travel outside your local map extract.

---

## 1. Local Self-Hosted Valhalla vs. Online Public Valhalla (FOSSGIS)

When `RUNCOACH_VALHALLA_URL` points to a local address (`localhost`, a private LAN IP, `*.local`, or a Docker Compose service like `http://valhalla:8002`), RunCoach automatically activates its **Local High-Quality Routing Mode**.

| Capability | Online Public OSM Valhalla (FOSSGIS) | Local Self-Hosted Valhalla (Docker) |
| :--- | :--- | :--- |
| **Setup required** | None — works immediately out of the box | ~15–25 min one-time Docker + tile build |
| **Rate limit & latency** | Strict fair-use limit (~1 req/s), ~250–600 ms/call | **Unlimited**, ~15–40 ms/call over LAN/localhost |
| **Solo route generation (3 options)** | ~12–25 seconds | **~2–5 seconds** |
| **Joint Run ("Samenloop") branch-out** | ~35–60 seconds (limited branch probes) | **~5–8 seconds** (broader branch search + multi-split retry) |
| **Anchor discovery** | Single Euclidean 16-sector `/locate` ring | **Multi-ring road-distance `/isochrone` + `/locate`** (3 concentric contours in 1 call — adapts to railways, canals & highways) |
| **Distance convergence** | 1 lean scaling step | **Bracketed secant loop** snapping every scaled via-point via `/locate` onto verified non-deadend roads |
| **Costing profiles** | `bicycle` (Hybrid) | **Dual costing:** `bicycle` (Hybrid) + runner-tuned `pedestrian` on easy runs (unlocks off-road forest & footpaths) |
| **Anti-overlap & loop synthesis** | Tangent headings + similarity filter | **Hard `exclude_locations`** on outbound-return loops & Joint Run shared prefixes + **spur-tip exclusion healing** |
| **Road & flow auditing** | Sampled 80-point `/trace_attributes` | **Full-precision `encoded_polyline` `/trace_attributes`** incl. traffic lights (`traffic_signals`) & busy road crossings |
| **Nature / water / lighting data** | Road class & OSM density only | **Optional local 200 m SQLite grid** (`data/osm_env.sqlite`) from the same `.osm.pbf` (`nature_pct`, `water_pct`, `lit_pct`) |
| **Joint Run split-point search** | Single split point | **Automatic nearby-intersection retry** (`-240 m` / `+200 m`) if first split causes a U-turn or low score |
| **Map coverage** | Worldwide | Your regional `.osm.pbf` extract + **automatic public FOSSGIS fallback** when traveling outside your extract or during tile updates |
| **Privacy & offline resilience** | Coordinates sent to public FOSSGIS server | **100% local** inside your network |
| **Hardware footprint (e.g. Netherlands)** | 0 MB RAM / 0 GB disk | **~100–350 MB RAM** at runtime (~4–6 GB RAM during initial tile build), **~6 GB disk** incl. SRTM elevation |

### Which should you choose?
- **Start with Online Public Valhalla (default)** if you want zero setup or only generate occasional solo routes.
- **Upgrade to Local Self-Hosted Valhalla** if you run regularly in one country/region, use Joint Runs ("Samenlopen"), want 2–5 second generation with near-zero dead-end spurs, or want forest/water/street-lighting-aware routes.

---

## 2. Hardware & Sizing Guidelines

Valhalla runs comfortably on low-power hardware (Intel N100 mini-PC, Raspberry Pi 5 8 GB, Synology/TrueNAS, or a small VPS). Only the **one-time tile build** needs extra RAM; steady-state routing uses memory-mapped tiles and stays very light:

| Region Extract (Geofabrik) | PBF Size | Peak Build RAM | Steady Runtime RAM | Disk Space (incl. SRTM) | Build Time (N100 / 3–4 cores) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Single province / US state (e.g. Noord-Brabant, Oregon) | ~150–400 MB | ~2 GB | ~80–150 MB | ~2–3 GB | ~3–6 min |
| Medium country (e.g. Netherlands, Belgium, Switzerland) | ~1.0–1.5 GB | ~4–6 GB | ~100–350 MB | ~6–8 GB | ~15–25 min |
| Large country (e.g. Germany, France, UK) | ~3.5–4.5 GB | ~8–12 GB | ~400–800 MB | ~15–22 GB | ~45–90 min |

> **Tip:** You only need the country or region where you normally run. Thanks to RunCoach's automatic `/locate` coverage check, routes requested while traveling abroad seamlessly fall back to `RUNCOACH_VALHALLA_FALLBACK_URL`.

---

## 3. Step-by-Step Setup (Docker Compose)

We recommend the maintained [`ghcr.io/gis-ops/docker-valhalla/valhalla`](https://github.com/gis-ops/docker-valhalla) image.

### Option A: Standalone Valhalla Container (e.g. dedicated VM/LXC or NAS)

Create a directory (e.g. `/opt/valhalla`) with `compose.yml`:

```yaml
services:
  valhalla:
    image: ghcr.io/gis-ops/docker-valhalla/valhalla:latest
    container_name: valhalla
    restart: unless-stopped
    ports:
      - "8002:8002"
    volumes:
      - ./custom_files:/custom_files
    environment:
      # Replace with your country/region from https://download.geofabrik.de/
      - tile_urls=https://download.geofabrik.de/europe/netherlands-latest.osm.pbf
      # Build SRTM elevation tiles so /height returns accurate elevation gain
      - build_elevation=True
      # Set your regional bounding box for SRTM elevation downloads (min_x,max_x,min_y,max_y)
      # Example below: Netherlands. Adjust for your own region!
      - min_x=3.2
      - max_x=7.3
      - min_y=50.7
      - max_y=53.6
      # Build routing tiles on first start (or when PBF changes)
      - build_tiles=True
      - build_tar=True
      - serve_tiles=True
      # Skip slow admin/time-zone DBs (not needed for running loops)
      - build_admins=False
      - build_time_zones=False
      - server_threads=3
      # Keep tile cache modest on low-RAM hosts (bytes; 512 MB = 512000000)
      - use_tiles_ignore_pbf=False
```

Start the initial build and follow progress:

```bash
mkdir -p /opt/valhalla/custom_files
cd /opt/valhalla
docker compose up -d
docker compose logs -f valhalla
```

Once you see Valhalla serving on port `8002` (takes ~15–25 minutes for the Netherlands):
1. Set `use_tiles_ignore_pbf=True` in `compose.yml` so future container restarts boot in **< 2 seconds** without re-hashing the `.osm.pbf`.
2. Optional (low-RAM hosts): limit Valhalla's in-memory tile cache in `./custom_files/valhalla.json` by setting `"mjolnir": { "max_cache_size": 512000000 }`, then restart with `docker compose up -d`.

### Option B: Side-by-Side with RunCoach's `compose.yml`

If you already run RunCoach via Docker Compose (see [DOCKER.md](DOCKER.md)), you can add the `valhalla` service directly to the same Docker network and point RunCoach to `RUNCOACH_VALHALLA_URL=http://valhalla:8002` (no host port exposure needed).

---

## 4. Optional: Local OSM Nature, Water & Street-Lighting Index (`osm_env.sqlite`)

Valhalla routes on road graphs and doesn't store nearby forests, parks, canals, or `lit=yes` coverage as a spatial layer. RunCoach includes [`scripts/build_osm_env_index.py`](../scripts/build_osm_env_index.py) to extract a compact 200 m grid SQLite database directly from the **exact same `.osm.pbf`** you downloaded for Valhalla:

- **Nature (`nature_pct`):** `landuse=forest,recreation_ground`, `natural=wood,heath,wetland`, `leisure=park,nature_reserve`
- **Water (`water_pct`):** `waterway=river,canal,stream`, `natural=water`
- **Street lighting (`lit_pct`):** ways tagged `lit=yes`

### Build the index (~3 minutes for the Netherlands, ~9 MB output)

```bash
# Install osmium-tool (Debian/Ubuntu)
sudo apt-get update && sudo apt-get install -y osmium-tool

# Build osm_env.sqlite from your regional PBF
python3 scripts/build_osm_env_index.py \
  /opt/valhalla/custom_files/netherlands-latest.osm.pbf \
  ./data/osm_env.sqlite
```

Copy `osm_env.sqlite` into RunCoach's `data/` directory (default path: `data/osm_env.sqlite`, or set `RUNCOACH_OSM_ENV_DB`). RunCoach opens it read-only (`< 2 ms` per track evaluation) and uses it to steer anchor discovery toward green corridors and display `% natuur` / `% verlicht` badges on route cards.

---

## 5. Connecting RunCoach

Add the following to your `config/env` (or `.env` in Docker):

```env
# Local Valhalla server (localhost, LAN IP, or Docker service name http://valhalla:8002)
RUNCOACH_VALHALLA_URL=http://localhost:8002

# Automatic fallback when traveling outside your local map extract or during tile updates
RUNCOACH_VALHALLA_FALLBACK_URL=https://valhalla1.openstreetmap.de

# Optional: local OSM nature/water/street-lighting SQLite index
RUNCOACH_OSM_ENV_DB=/path/to/runcoach/data/osm_env.sqlite
```

Restart RunCoach (`docker compose restart` or `systemctl --user restart runcoach-web.service runcoach-bot.service`).

### How automatic fallback works
Before generating routes for a start coordinate `(lat, lon)`, RunCoach performs a lightweight cached `POST /locate` check (~4 ms) against your local Valhalla server:
- If the local server responds with nearby road edges → **local mode** is used (`metrics["backend"] == "local"`).
- If the local server is temporarily offline (e.g. during a monthly tile rebuild) **or** returns `edges: null` (e.g. you are on vacation in another country) → RunCoach **automatically falls back** to `RUNCOACH_VALHALLA_FALLBACK_URL` (`metrics["backend"] == "fossgis"`).

No region bounding boxes need to be configured in RunCoach — it works automatically with any Geofabrik extract worldwide.

---

## 6. Monthly Map Updates (Optional)

OSM footpaths and cycleways change over time. You can refresh your tiles once a month overnight with a simple script + cron/systemd timer (RunCoach automatically uses the public fallback during the ~20-minute rebuild):

```bash
#!/usr/bin/env bash
set -euo pipefail
cd /opt/valhalla
nice -n 10 ionice -c 2 -n 7 \
  curl -fsSL -o custom_files/region-latest.osm.pbf.new \
  https://download.geofabrik.de/europe/netherlands-latest.osm.pbf
mv custom_files/region-latest.osm.pbf.new custom_files/netherlands-latest.osm.pbf

# Trigger clean tile rebuild (temporarily force_rebuild=True)
docker compose stop valhalla
rm -rf custom_files/valhalla_tiles custom_files/valhalla_tiles.tar
docker compose run --rm -e use_tiles_ignore_pbf=False -e serve_tiles=False valhalla
docker compose up -d valhalla

# Optional: rebuild osm_env.sqlite from the fresh PBF
python3 /path/to/runcoach/scripts/build_osm_env_index.py \
  custom_files/netherlands-latest.osm.pbf \
  /path/to/runcoach/data/osm_env.sqlite
```

---

## 7. Quick Verification

```bash
# 1. Check Valhalla health & loaded actions
curl -fsS http://localhost:8002/status

# 2. Check /locate inside your region (should return non-null "edges")
curl -fsS -X POST http://localhost:8002/locate \
  -H 'Content-Type: application/json' \
  -d '{"locations":[{"lat":52.0907,"lon":5.1214}],"costing":"bicycle"}'

# 3. Generate a test route via RunCoach CLI
python3 cli.py route runner_a
```
