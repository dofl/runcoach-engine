# Configuration

Settings come from, highest priority first: the process environment, `~/.config/runcoach/env`, `config/env`. With Docker, `.env` is the process environment. Watch links, the AI coach key, routes and training preferences are set in the app. [`.env.example`](../.env.example) is a starting point.

| Variable | Default | Purpose |
|---|---|---|
| `RUNCOACH_WEB_HOST` / `RUNCOACH_WEB_PORT` | `0.0.0.0` / `8765` | Where the web app listens |
| `RUNCOACH_PORT` | `8765` | Docker only: published port |
| `RUNCOACH_PUBLIC_BASE_URL` | `http://127.0.0.1:8765` | Address of the app: ICS links, Strava callback; `https://` makes the cookie `Secure` |
| `RUNCOACH_DB_PATH` | `data/runcoach.db` | Database; other data is kept next to it |
| `RUNCOACH_TZ` | `Europe/Amsterdam` | App timezone. In Docker also set `TZ` for the schedule |
| `RUNCOACH_RUNNER_A_PASSWORD` / `_B_` | random | Passwords of the two seeded users (first start only) |
| `RUNCOACH_LOGIN_QUICK_USERS` | empty | Name buttons on the login page, `id:Label,id:Label` |
| `RUNCOACH_DEFAULT_ATHLETE` | `runner_b` | Athlete used by CLI commands without one |
| `RUNCOACH_CLIENT_IP_HEADER` | empty | Visitor address header behind a proxy, see [DOCKER.md](DOCKER.md#reverse-proxy--https) |
| `RUNCOACH_WEATHER_LAT` / `_LON` / `_LOCATION` | Utrecht | Default location of seeded runners |
| `RUNCOACH_LOG_LEVEL` | `INFO` | Logging |
| `STRAVA_CLIENT_ID` / `STRAVA_CLIENT_SECRET` | empty | Strava OAuth app |
| `RUNCOACH_TELEGRAM_BOT_TOKEN[_<ATHLETE_ID>]` | empty | Telegram bot, shared or per athlete |
| `RUNCOACH_TELEGRAM_ALLOWED_CHAT_IDS` | empty | Chats the bot answers |
| `RUNCOACH_VAPID_SUBJECT` | `mailto:runcoach@example.com` | Contact sent to browser push services |
| `RUNCOACH_OVERPASS_URL` / `RUNCOACH_TILE_URL` | public OpenStreetMap servers | Map data and map images |
| `RUNCOACH_RUNGO_EMAIL` / `_PASSWORD` (`_<ATHLETE_ID>`) | empty | RunGo push, see [ROUTING.md](ROUTING.md) |
| `RUNCOACH_AGY_ENABLED` | `1` | `0` never uses the `agy` CLI for the coach (it is only used when installed) |
| `RUNCOACH_COACH_PROVIDER`, `ANTHROPIC_API_KEY`, `RUNCOACH_CLAUDE_*` | | See [COACH_CLAUDE_SETUP.md](COACH_CLAUDE_SETUP.md) |

Schedule variables (`RUNCOACH_SYNC_MINUTES`, `RUNCOACH_*_AT`) are listed in [DOCKER.md](DOCKER.md#schedule-scheduler-service-local-time--tz). `docker/scheduler.py` reads them from the process environment only, not from `config/env`.
