"""Minimal in-container scheduler for the RunCoach CLI jobs (replaces host cron/systemd timers).

Runs `python cli.py <job>` on a schedule, in local time (TZ):

  check           at start and every 15 minutes: the connections whose turn it is (see checks.py)
  sync            every RUNCOACH_SYNC_MINUTES (default 30)
  daily-briefing  daily at RUNCOACH_DAILY_BRIEFING_AT (default 07:00)   -- only if a Telegram token is set
  briefing        Mondays at RUNCOACH_WEEKLY_BRIEFING_AT (default 07:30) -- only if a Telegram token is set
  route-push      daily at RUNCOACH_ROUTE_PUSH_AT (default 20:00)       -- tomorrow's route, opt-in per athlete
  audit           Sundays at RUNCOACH_AUDIT_AT (default 20:00)
  weekly-plan     Sundays at RUNCOACH_WEEKLY_PLAN_AT (default 21:00)

Set any *_AT variable to "off" to disable that job. Stdlib only.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
CHECK_MIN = 15  # each check has its own, longer interval


def log(msg: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} [scheduler] {msg}", flush=True)


def run(job: str, *args: str) -> None:
    log(f"start {job}")
    t0 = time.monotonic()
    try:
        proc = subprocess.run([sys.executable, "cli.py", job, *args], cwd=APP, capture_output=True, text=True, timeout=3600)
        out = (proc.stdout + proc.stderr).strip()
        if out:
            print(out[-4000:], flush=True)
        log(f"done {job} rc={proc.returncode} in {time.monotonic() - t0:.0f}s")
    except subprocess.TimeoutExpired:
        log(f"timeout {job}")


def at(name: str, default: str) -> tuple[int, int] | None:
    raw = os.environ.get(name, default).strip().lower()
    if raw in ("", "off", "0", "false", "no"):
        return None
    h, m = raw.split(":")
    return int(h), int(m)


def next_daily(now: datetime, hm: tuple[int, int], weekday: int | None = None) -> datetime:
    cand = now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
    while cand <= now or (weekday is not None and cand.weekday() != weekday):
        cand += timedelta(days=1)
    return cand


def main() -> None:
    telegram = bool(os.environ.get("RUNCOACH_TELEGRAM_BOT_TOKEN", "").strip()) or any(
        k.startswith("RUNCOACH_TELEGRAM_BOT_TOKEN_") and v.strip() for k, v in os.environ.items()
    )
    sync_min = int(os.environ.get("RUNCOACH_SYNC_MINUTES", "30"))
    timed: list[tuple[str, tuple[int, int], int | None]] = []
    for job, var, default, wd, needs_tg in (
        ("daily-briefing", "RUNCOACH_DAILY_BRIEFING_AT", "07:00", None, True),
        ("briefing", "RUNCOACH_WEEKLY_BRIEFING_AT", "07:30", 0, True),
        ("route-push", "RUNCOACH_ROUTE_PUSH_AT", "20:00", None, False),
        ("audit", "RUNCOACH_AUDIT_AT", "20:00", 6, False),
        ("weekly-plan", "RUNCOACH_WEEKLY_PLAN_AT", "21:00", 6, False),
    ):
        hm = at(var, default)
        if hm and (telegram or not needs_tg):
            timed.append((job, hm, wd))

    now = datetime.now()
    due: dict[str, datetime] = {job: next_daily(now, hm, wd) for job, hm, wd in timed}
    if sync_min > 0:
        due["sync"] = now + timedelta(seconds=60)  # first sync shortly after start
    due["check"] = now + timedelta(seconds=15)
    started = True
    for job, when in sorted(due.items(), key=lambda kv: kv[1]):
        log(f"next {job}: {when:%a %Y-%m-%d %H:%M}")

    while due:
        job, when = min(due.items(), key=lambda kv: kv[1])
        wait = (when - datetime.now()).total_seconds()
        if wait > 0:
            time.sleep(min(wait, 300))  # re-check at least every 5 min (clock changes / DST)
            continue
        run(job, *(["--startup"] if job == "check" and started else []))
        now = datetime.now()
        if job == "check":
            started = False
            due[job] = now + timedelta(minutes=CHECK_MIN)
        elif job == "sync":
            due[job] = now + timedelta(minutes=sync_min)
        else:
            hm, wd = next((h, w) for j, h, w in timed if j == job)
            due[job] = next_daily(now, hm, wd)


if __name__ == "__main__":
    main()
