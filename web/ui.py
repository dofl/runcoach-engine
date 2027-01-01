"""RunCoach Frontend Orchestrator — Jinja2-rendered TrainAsONE-Style Adaptive Running Platform."""

from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import urlparse

from config import Settings
from db import Database
from engine.adherence import match_activities_to_planned
from engine.season import distance_label, race_label
from service import RunCoachService
from web.analytics import compute_fitness_timeseries, compute_weekly_duration_bars
from web.components import PAUSE_STOPS, esc, pause_goes_on, pause_help
from web.components.analytics_view import render_analytics_view
from web.components.checkin import render_checkin_card
from web.components.joint import joint_choices
from web.components.notifications_view import render_notifications_view
from web.components.overview import render_overview_view
from web.components.planning import render_calendar_window_payload, render_planning_view
from web.components.settings import render_settings_view
from web.components.training_log import render_training_log_view
from web.components.warnings import render_warnings
from web.templating import render_template_str


def _group_activities_by_date(
    activities: list,
    adherence_map: dict,
    start_date: date,
    end_date: date,
) -> dict[date, list[tuple]]:
    """Group running activities by date (longest run first), paired with planned workout & adherence."""
    grouped: dict[date, list[tuple]] = {}
    for a in activities:
        if (
            a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
            and start_date <= a.run_date <= end_date
        ):
            pw, adh = adherence_map.get(a.activity_id, (None, None))
            grouped.setdefault(a.run_date, []).append((a, pw, adh))
    for _d, items in grouped.items():
        items.sort(key=lambda item: (item[2] is not None, item[0].moving_time_sec), reverse=True)
    return grouped


def _watch_sync_pill(service: RunCoachService, athlete) -> str:
    """Truthful watch-sync status, derived from the athlete's push connection (integrations/watch_providers.py)."""
    settings_href = f"/?athlete={esc(athlete.athlete_id)}&tab=settings"
    provider = service.watch.push_provider(athlete)
    if provider is None:
        return (
            f"<a class='pill pill-neutral' href='{settings_href}' "
            "title='Koppel je horloge in Instellingen om trainingen naar je horloge te sturen'>"
            "Horloge niet gekoppeld</a>"
        )
    if athlete.shadow_mode:
        return f"<span class='pill pill-amber' title='{esc(pause_help(bool(service.joint_partners(athlete.athlete_id))))}'>Horloge gepauzeerd</span>"
    last = service.db.last_sync_log(athlete.athlete_id, "watch_push")
    if not last:
        return (
            "<span class='pill pill-neutral' title='Gekoppeld; de eerste push volgt bij de volgende sync of herberekening'>"
            "Watch-sync: nog geen push</span>"
        )
    when = str(last.get("created_at") or "")[:16]
    if last.get("status") == "error":
        return (
            f"<a class='pill pill-red' href='{settings_href}' title='{esc(when)} UTC: {esc(str(last.get('message') or '')[:200])}'>"
            "Watch-sync fout</a>"
        )
    if last.get("status") == "skipped" and "Garmin beperkt" in str(last.get("message")):
        return (
            f"<a class='pill pill-amber' href='{settings_href}' title='{esc(str(last.get('message'))[:200])}'>"
            "Watch-sync wacht</a>"
        )
    return (
        f"<span class='pill pill-green' title='Laatste push via {esc(provider.label)}: {esc(when)} UTC. "
        "Je horloge haalt de trainingen op bij de volgende sync.'>Watch-sync actief</span>"
    )


def build_calendar_window_json(
    service: RunCoachService,
    athlete_id: str,
    window_start: date,
    num_weeks: int = 2,
    selected_date: date | None = None,
) -> dict | None:
    """Build JSON payload for the interactive AJAX calendar window endpoint (supports unlimited history)."""
    athlete = service.db.get_athlete(athlete_id)
    if not athlete:
        return None
    today = date.today()
    num_weeks = max(1, min(3, int(num_weeks)))
    win_start = window_start - timedelta(days=window_start.weekday())
    win_end = win_start + timedelta(days=num_weeks * 7 - 1)

    activities = service.db.list_activities(
        athlete.athlete_id, since=win_start, until=win_end, running_only=True
    )
    workouts = service.db.list_planned_workouts(
        athlete.athlete_id, start_date=win_start, end_date=win_end
    )
    adherence_map = match_activities_to_planned(activities, workouts)
    activities_by_date = _group_activities_by_date(activities, adherence_map, win_start, win_end)
    existing_overrides = service.db.list_day_overrides(athlete.athlete_id, win_start, win_end)
    joint = joint_choices(service, athlete.athlete_id, win_start, win_end)
    routes_by_date = {
        w.scheduled_date: service.db.list_workout_routes(athlete.athlete_id, w.scheduled_date)
        for w in workouts
        if w.scheduled_date >= today and w.status not in ("skipped", "missed")
    }

    return render_calendar_window_payload(
        athlete=athlete,
        today=today,
        window_start=win_start,
        num_weeks=num_weeks,
        existing_overrides=existing_overrides,
        workouts=workouts,
        activities_by_date=activities_by_date,
        selected_date=selected_date,
        joint=joint,
        routes_by_date=routes_by_date,
        rungo_enabled=service.routing.is_rungo_enabled_for(athlete),
        garmin_enabled=service.routing.is_garmin_enabled_for(athlete),
        warnings=_day_notes(service, athlete.athlete_id),
    )


def _day_notes(service: RunCoachService, athlete_id: str) -> dict[date, list[str]]:
    """Per day the warnings about its run, or why it is a rest day after a long run."""
    return {d: [text] for d, text in service.rest_reasons(athlete_id).items()} | service.run_warnings(athlete_id)


def _quick_logins(db: Database, configured: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    """The login buttons, only for people who exist: they fill in the name. Set up with a username or runner id."""
    users = db.list_users()
    found: dict[str, str] = {}
    for key, label in configured:
        user = next((u for u in users if u["username"] == key), None) or next((u for u in users if u["athlete_id"] == key), None)
        user = user or next(iter(db.login_accounts(key)), None)
        athlete = db.get_athlete(user["athlete_id"]) if user else None
        if athlete:
            # The configured label stays as long as nobody changed the demo name
            unchanged = athlete.name == athlete.athlete_id.replace("_", " ").title()
            found.setdefault(athlete.name, label if unchanged else athlete.name)
    return tuple(found.items())


def render_login_page(error_msg: str = "", settings: Settings | None = None, db: Database | None = None) -> str:
    quick_users = settings.login_quick_users if settings else ()
    if db:
        gone = db.deleted_athlete_ids()  # no login button for a deleted user
        quick_users = _quick_logins(db, tuple((u, label) for u, label in quick_users if u not in gone))
    host_label = "RunCoach"
    if settings and settings.public_base_url:
        host_label = urlparse(settings.public_base_url).netloc or settings.public_base_url
    return render_template_str("login.html", error_msg=error_msg, quick_users=quick_users, host_label=host_label)


def render_dashboard(
    service: RunCoachService,
    selected_id: str,
    session_user: dict,
    flash_msg: str = "",
    active_tab: str = "plan",
    section: str = "",
) -> str:
    is_admin = bool(session_user.get("is_admin"))
    own_id = session_user["athlete_id"]
    if not is_admin:
        selected_id = own_id

    # Switched-off runners disappear from the switcher; Settings can bring them back
    athletes = service.db.list_athletes(active_only=True) if is_admin else [service.db.get_athlete(own_id)]
    athletes = [a for a in athletes if a is not None]
    athlete = service.db.get_athlete(selected_id) or (athletes[0] if athletes else None)
    if not athlete:
        return "<h1>Geen atleet gevonden</h1>"

    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    plan_end = week_start + timedelta(days=20)
    workouts = service.db.list_planned_workouts(
        athlete.athlete_id, start_date=week_start, end_date=plan_end
    )
    future_workouts = [w for w in workouts if w.scheduled_date >= today and w.status not in ("skipped", "missed")]
    has_stale_past_planned = any(w.scheduled_date < today and w.status == "planned" for w in workouts)
    if (
        has_stale_past_planned
        or not future_workouts
        or max(w.scheduled_date for w in future_workouts) < (week_start + timedelta(days=13))
    ):
        _, snap, _ = service.recalculate_plan(
            athlete.athlete_id,
            as_of=today,
            fetch_weather=False,
            sync_external_calendar=False,
            push_to_watch=False,
        )
        workouts = service.db.list_planned_workouts(
            athlete.athlete_id, start_date=week_start, end_date=plan_end
        )
        future_workouts = [w for w in workouts if w.scheduled_date >= today and w.status not in ("skipped", "missed")]
        athlete = service.db.get_athlete(athlete.athlete_id) or athlete
    else:
        snap = service.get_snapshot(athlete.athlete_id, as_of=today)

    activities = service.db.list_activities(athlete.athlete_id, since=today - timedelta(days=140))
    recent_runs = [
        a for a in reversed(activities)
        if a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
    ][:15]
    series = compute_fitness_timeseries(athlete, activities, future_workouts, today)
    weekly_bars = compute_weekly_duration_bars(activities, workouts, today)
    wellness_days = service.db.list_wellness(athlete.athlete_id, since=today - timedelta(days=90), until=today)
    all_planned_60d = service.db.list_planned_workouts(
        athlete.athlete_id, start_date=today - timedelta(days=60), end_date=plan_end
    )
    adherence_map = match_activities_to_planned(activities, all_planned_60d, athlete=athlete)
    activities_by_date = _group_activities_by_date(activities, adherence_map, week_start, plan_end)
    earliest_date = service.db.get_earliest_activity_date(athlete.athlete_id)
    latest_adherence = next(
        ((a, *adherence_map[a.activity_id]) for a in recent_runs if a.activity_id in adherence_map),
        None,
    )
    existing_overrides = service.db.list_day_overrides(athlete.athlete_id, week_start, plan_end)
    intervals_ok = service.intervals.is_configured(athlete)
    watch_pill_html = _watch_sync_pill(service, athlete)
    can_push = service.watch.push_provider(athlete) is not None

    base_url = service.settings.public_base_url
    ics_url = f"{base_url}/calendar/{athlete.athlete_id}/{athlete.ics_token}.ics"
    webcal_url = ics_url.replace("https://", "webcal://").replace("http://", "webcal://")

    athlete.preferences.refresh_goal(today)
    goal = athlete.preferences.goal
    goal_labels = {
        "general_fitness": "Conditie & Basis",
        "5k": "5 km",
        "10k": "10 km",
        "half_marathon": "Halve marathon",
        "marathon": "Marathon",
    }
    goal_title = goal.race_name or (distance_label(goal).capitalize() if goal.custom else goal_labels.get(goal.goal_type, goal.goal_type))
    if goal.race_date and goal.race_date >= today:
        goal_sub = f"Over {(goal.race_date - today).days} dagen ({goal.race_date.strftime('%d-%m-%Y')})"
        later = [r for r in athlete.preferences.races if r.race_date and r.race_date > goal.race_date]
        if later:
            goal_sub += f", daarna {race_label(later[0])} op {later[0].race_date.strftime('%d-%m-%Y')}"
    else:
        goal_sub = f"Doorlopend · {athlete.preferences.runs_per_week}× per week"

    routes_by_date = {
        w.scheduled_date: service.db.list_workout_routes(athlete.athlete_id, w.scheduled_date)
        for w in future_workouts
    }
    rungo_ok = service.routing.is_rungo_enabled_for(athlete)
    garmin_ok = service.routing.is_garmin_enabled_for(athlete)

    warnings = _day_notes(service, athlete.athlete_id)

    # Also the planner's 14 days, which can end after the calendar
    joint = joint_choices(service, athlete.athlete_id, week_start, max(plan_end, today + timedelta(days=13)))
    partner_overrides = {
        p.athlete_id: service.db.list_day_overrides(p.athlete_id, today, today + timedelta(days=13)) for p in joint.partners
    }

    checkin_html = render_checkin_card(
        athlete.athlete_id,
        today,
        service.db.get_latest_readiness(athlete.athlete_id, today),
        snap.wellness_summary or {},
        has_watch=service.has_watch(athlete),
    )
    overview_html, sheet_templates_html = render_overview_view(
        athlete, snap, today, week_start, workouts, future_workouts, activities, existing_overrides, goal_title, goal_sub,
        latest_adherence=latest_adherence,
        routes_by_date=routes_by_date,
        rungo_enabled=rungo_ok,
        garmin_enabled=garmin_ok,
        warnings=warnings,
        joint=joint,
        checkin_html=checkin_html,
    )
    planning_html = render_planning_view(
        athlete,
        today,
        week_start,
        existing_overrides,
        workouts,
        activities_by_date=activities_by_date,
        earliest_date=earliest_date,
        joint=joint,
        partner_overrides=partner_overrides,
        routes_by_date=routes_by_date,
        rungo_enabled=rungo_ok,
        garmin_enabled=garmin_ok,
        warnings=warnings,
    )
    analytics_html = render_analytics_view(
        athlete, snap, series, weekly_bars=weekly_bars, wellness_days=wellness_days
    )
    training_log_html = render_training_log_view(athlete, snap, recent_runs, adherence_map=adherence_map)
    from integrations.web_push import WebPushManager

    wp = WebPushManager(
        service.db,
        service.settings.db_path.parent,
        subject=service.settings.vapid_subject,
    )
    coach_msgs = service.db.list_coach_messages(athlete.athlete_id, limit=40)
    app_notifs = service.mark_cancellable(athlete.athlete_id, service.db.list_notifications(athlete.athlete_id, limit=25))
    push_subs = service.db.list_push_subscriptions(athlete.athlete_id)
    if active_tab == "notifications":
        service.db.mark_notifications_read(athlete.athlete_id)
        unread_notifs = 0
    else:
        unread_notifs = service.db.count_unread_notifications(athlete.athlete_id)

    notifications_html = render_notifications_view(athlete=athlete, messages=coach_msgs, notifications=app_notifs)
    settings_html = render_settings_view(
        service, athlete, session_user, is_admin, intervals_ok, ics_url, webcal_url,
        push_subs=push_subs, vapid_public_key=wp.public_key_b64url, section=section, snap=snap,
    )

    valid_tabs = {"plan", "schedule", "analytics", "recovery", "notifications", "settings"}
    if active_tab not in valid_tabs:
        active_tab = "plan"

    view_titles = {
        "plan": "Dashboard",
        "schedule": "Kalender & Planning",
        "analytics": "Grafieken & Analyse",
        "recovery": "Geschiedenis",
        "notifications": "Coach & Meldingen",
        "settings": "Instellingen",
    }

    return render_template_str(
        "dashboard.html",
        athlete=athlete,
        athletes=athletes,
        session_user=session_user,
        session_name=(service.db.get_athlete(own_id) or athlete).name,
        active_tab=active_tab,
        view_title=view_titles[active_tab],
        watch_pill_html=watch_pill_html,
        can_push=can_push,
        pause_title=pause_help(bool(joint.partners)) if athlete.shadow_mode else f"Pauzeren stopt {PAUSE_STOPS}. {pause_goes_on(bool(joint.partners))}",
        flash_msg=flash_msg.partition("\n")[0],
        flash_warnings_html=render_warnings(flash_msg.split("\n")[1:]),
        show_push_banner=len(push_subs) == 0,
        vapid_public_key=wp.public_key_b64url,
        unread_notifs=unread_notifs,
        overview_html=overview_html,
        planning_html=planning_html,
        analytics_html=analytics_html,
        training_log_html=training_log_html,
        notifications_html=notifications_html,
        settings_html=settings_html,
        sheet_templates_html=sheet_templates_html,
    )
