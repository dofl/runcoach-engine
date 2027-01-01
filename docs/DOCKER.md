# Running RunCoach with Docker

## Quick start

```bash
cp .env.example .env          # edit: at least RUNCOACH_PUBLIC_BASE_URL and both runner passwords
docker compose up -d --build
docker compose logs -f web    # http://localhost:8765
```

Three services share one image:

| Service | Command | Purpose |
|---|---|---|
| `web` | `python cli.py web` | Dashboard, API, ICS feed, Web Push (port 8765) |
| `scheduler` | `python docker/scheduler.py` | Runs the periodic CLI jobs (see below). Without it nothing syncs or re-plans automatically |
| `bot` | `python cli.py bot` | Telegram coach bot. Optional, start with `--profile telegram` |

## Schedule (scheduler service, local time = `TZ`)

| Job | Default | Variable | Notes |
|---|---|---|---|
| `sync` | every 30 min | `RUNCOACH_SYNC_MINUTES` (`0` = off) | Intervals.icu / Strava / calendar sync + re-plan |
| `daily-briefing` | daily 07:00 | `RUNCOACH_DAILY_BRIEFING_AT` | Web push or Telegram; does nothing for athletes with neither |
| `briefing` | Monday 07:30 | `RUNCOACH_WEEKLY_BRIEFING_AT` | Web push or Telegram; does nothing for athletes with neither |
| `route-push` | daily 20:00 | `RUNCOACH_ROUTE_PUSH_AT` | Routes vooruit klaarzetten: puts the routes of the planned runs on Garmin Connect and in RunGo (default 14 days ahead, set in Settings) and removes unneeded app courses and routes, for athletes who enabled it in Settings |
| `audit` | Sunday 20:00 | `RUNCOACH_AUDIT_AT` | Algorithm sanity audit (`data/audits/`) |
| `weekly-plan` | Sunday 21:00 | `RUNCOACH_WEEKLY_PLAN_AT` | Locks in next week's plan |

Set any `*_AT` to `off` to disable it. Change `TZ` in `.env` for another timezone (default `Europe/Amsterdam`).

## Data & persistence

| Volume | Container path | Contents |
|---|---|---|
| `runcoach_data` | `/app/data` | `runcoach.db` (SQLite, WAL), VAPID keys, audits, `initial_credentials.txt` |
| `runcoach_config` | `/app/config` | `env` file written by the web UI (e.g. Strava app credentials saved in Settings) |

Values in `.env` (process environment) take precedence over values saved via the UI in `/app/config/env`.

First start seeds two demo athletes, `runner_a` (admin) and `runner_b`. If the passwords aren't set in `.env`,
random ones are written to `/app/data/initial_credentials.txt`:

```bash
docker compose exec web cat data/initial_credentials.txt
docker compose exec web python cli.py set-password '<name>' '<new password>'
```

Backup (consistent while running). Make one before upgrading and before deleting a user at Settings > Beheer: deleting cannot be undone. A backup still holds deleted users, and the Garmin tokens in `data/garmin/` are not part of it:

```bash
docker compose exec web python -c "import sqlite3; s=sqlite3.connect('data/runcoach.db'); d=sqlite3.connect('data/backup.db'); s.backup(d)"
docker compose cp web:/app/data/backup.db ./runcoach-backup.db
```

## Reverse proxy / HTTPS

- Set `RUNCOACH_PUBLIC_BASE_URL=https://your.host`. It is used for ICS links, the Strava OAuth callback, and the cookie `Secure` flag.
- The proxy should send `X-Forwarded-Proto` and `X-Forwarded-For`.
- Wrong passwords are limited per visitor address (10 per 10 minutes). RunCoach takes the **last** `X-Forwarded-For`
  entry (the one your proxy added), and only when the connection comes from a private or local address.
  Otherwise it uses the address of the connection itself.
- Behind **Cloudflare**, set `RUNCOACH_CLIENT_IP_HEADER=CF-Connecting-IP`. Without it, visitors can share one
  Cloudflare address (when Cloudflare connects to RunCoach itself or to another proxy in front of it; a Cloudflare
  Tunnel straight to RunCoach is fine), so a stranger's wrong passwords can block your login for up to 10 minutes. Set it only when RunCoach cannot be reached around Cloudflare.
- Two proxies behind each other, or a proxy with a public address: set `RUNCOACH_CLIENT_IP_HEADER` to a header
  that your proxy overwrites with the visitor's address (for example `X-Real-IP`).
- A user (name and older usernames count together) with 30 wrong passwords in 10 minutes gets only 3 tries per address. It is never closed completely.
- Web Push (PWA notifications) only works over HTTPS.

## Updating

```bash
git pull && docker compose up -d --build
```

## Not included

- The Antigravity (`agy`) CLI isn't in the image. For an AI coach, link OpenRouter or set up Claude
  (see [COACH_CLAUDE_SETUP.md](COACH_CLAUDE_SETUP.md)); without one the chat uses the local Dutch parser (`coach/nl_parser.py`).
