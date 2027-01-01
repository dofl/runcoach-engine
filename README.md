<p align="center">
  <img src="web/static/icon-192.png" width="96" height="96" alt="RunCoach logo">
</p>

# RunCoach

A self-hosted, adaptive running coach for a small group of runners, such as a household. It reads your runs and recovery data from your watch, plans the coming weeks, sends the workouts back to the watch and suggests running loops from your start point. Python, Flask and SQLite; no subscription.

The web app is in **Dutch**. The screenshots show invented runners and data.

![Dashboard with the next run, its steps, a route, fit scores and injury risk estimate](docs/images/dashboard.png)

## Features

- **Adaptive plan**: training for general fitness or 5 km up to marathon, with one or more race dates. It is recalculated from what you actually ran, your recovery and the days you can run.
- **Structured workouts** with pace or heart-rate targets, on Garmin (direct or through Intervals.icu) or Apple Watch (through Intervals.icu and an iPhone app).
- **Running loops** planned on your own server from OpenStreetMap data, with GPX and TCX export.
- **Running together**: two runners share a run, and the one with the longer session continues alone.
- **History and charts**: planned against done, load, HRV, resting heart rate, sleep and race time estimates.
- **Extras**: calendar feed (`.ics`), push notifications (HTTPS only), Telegram bot, archive import from Garmin or Strava, optional AI coach chat.

| Calendar | Route |
|---|---|
| ![Three-week calendar with planned and completed runs](docs/images/calendar.png) | ![Running loop of 4.5 km on an OpenStreetMap map, with route figures and GPX and TCX buttons](docs/images/route.png) |
| **Charts** | **Settings** |
| ![Weekly running minutes and a fitness and fatigue chart](docs/images/charts.png) | ![Training settings with a weekly schedule per day](docs/images/settings.png) |

<p align="center">
  <img src="docs/images/phone-dark.png" width="300" alt="Dashboard on a phone in the dark theme, showing a long run in three steps">
</p>

## Quick start

### Docker

```bash
git clone https://github.com/maxjanssen96/runcoach-engine.git
cd runcoach-engine
cp .env.example .env
# edit .env: both runner passwords, and RUNCOACH_PUBLIC_BASE_URL (see below)
docker compose up -d --build
```

Open `http://<your-server>:8765`. This starts the web app and a scheduler for syncing and planning. More in [docs/DOCKER.md](docs/DOCKER.md).

### Local (Python 3.12 or newer)

```bash
git clone https://github.com/maxjanssen96/runcoach-engine.git
cd runcoach-engine
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -r requirements-garmin.txt   # optional: direct Garmin connection
mkdir -p config
cp .env.example config/env
chmod 600 config/env
# edit config/env: both runner passwords, and RUNCOACH_PUBLIC_BASE_URL (see below)
.venv/bin/python cli.py web
```

For automatic syncing and planning, also keep the scheduler running (second terminal or a service):

```bash
.venv/bin/python docker/scheduler.py
```

### First login

- Set `RUNCOACH_PUBLIC_BASE_URL` to the address you open in the browser, for example `http://192.168.1.10:8765`. With the example `https://` value, signing in over plain HTTP does not work.
- The first start creates two users, `runner_a` (admin) and `runner_b`, with the passwords from your env file (random when you leave a line out). They are also written to `data/initial_credentials.txt`; remove that file once you have signed in.
- Then: pick your watch under *Instellingen → Horloge*, link it, and set your start point under *Instellingen → Routes*.

Adding runners and resetting passwords: [docs/USERS.md](docs/USERS.md).

## Configuration

Most things are set in the app. The environment file (`.env` for Docker, `config/env` locally) holds the server settings:

| Variable | Purpose |
|---|---|
| `RUNCOACH_PUBLIC_BASE_URL` | Address of the app; used for links, OAuth and secure cookies |
| `RUNCOACH_RUNNER_A_PASSWORD`, `RUNCOACH_RUNNER_B_PASSWORD` | Passwords of the first two users |
| `RUNCOACH_WEATHER_LAT`, `_LON`, `_LOCATION` | Default location for new runners |
| `STRAVA_CLIENT_ID`, `STRAVA_CLIENT_SECRET` | Your own Strava API app (optional) |
| `RUNCOACH_TELEGRAM_BOT_TOKEN` | Telegram bot (optional) |

All variables: [docs/CONFIGURATION.md](docs/CONFIGURATION.md).

## Limits

- **Not medical advice.** The app does not diagnose or detect injury or illness. With pain or complaints, stop and see a doctor or physiotherapist.
- **Own heuristics on top of research.** It uses published models (such as Daniels VDOT, Banister TRIMP, Minetti grade adjustment, Riegel race prediction). How they are combined, the thresholds, the injury risk, recovery, fit and route scores and the tendon load are the app's own estimates. None of this has been validated in a study of the app.
- Race times and paces are estimates. With little or poor data they can be far off.
- Direct Garmin workout and course upload uses an unofficial library; Garmin can break or limit it.
- Routes are only as good as the OpenStreetMap data. Check that a route is safe and open.
- Dutch interface only. The weather timezone is fixed to Europe/Amsterdam.

## Privacy

Your database stays on your server. Data leaves it for these services:

| Service | What it gets | When |
|---|---|---|
| Garmin | Login or API key; planned workouts and route courses (a course starts at your start point) | If linked |
| Intervals.icu | API key; planned workouts | If linked |
| Strava | Sign-in only; RunCoach reads activities | If linked |
| Open-Meteo | Your weather coordinates and run dates; place names you search | Planning and syncing |
| OpenStreetMap services (Overpass, tiles, Nominatim) and AWS elevation tiles | The area around a start point, map tiles you view, places you search or pick | Routes and maps |
| AI provider (OpenRouter, Anthropic or the `agy` CLI) | Name, goal, plan, load figures; with OpenRouter or Anthropic also **runs with pace and heart rate, sleep, HRV, resting heart rate and reported pain or illness** | Only if configured |
| Telegram, browser push services, RunGo | Messages with your plan and results (push is encrypted); RunGo gets routes | If enabled |

Details: [docs/PRIVACY.md](docs/PRIVACY.md).

## Documentation

- [Docker: schedule, backup, reverse proxy, updating](docs/DOCKER.md)
- [Configuration](docs/CONFIGURATION.md) · [Users and passwords](docs/USERS.md) · [Privacy](docs/PRIVACY.md)
- [Watches](docs/WATCHES.md) · [Garmin](docs/GARMIN.md) · [Routes](docs/ROUTING.md) · [AI coach](docs/COACH_CLAUDE_SETUP.md)
- [Architecture](docs/ARCHITECTURE.md) · [Development and tests](docs/DEVELOPMENT.md) · [CLAUDE.md](CLAUDE.md) for coding agents

Back up the database before upgrading ([how](docs/DOCKER.md#data--persistence)).
