"""Authentication & account routes (/login, /logout, /actions/change_password)."""

from __future__ import annotations

import time

from flask import Blueprint, Response, request

from web.state import (
    LOGIN_MAX_PER_IP,
    LOGIN_MAX_PER_IP_WHEN_BUSY,
    LOGIN_USERNAME_BUSY,
    SESSION_COOKIE,
    add_failure,
    client_ip,
    current_user,
    get_service,
    get_session_token,
    get_state,
    is_https,
    recent_failures,
    resolve_form_athlete,
    see_other,
)
from web.ui import render_login_page

auth_bp = Blueprint("auth", __name__)


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    svc = get_service()
    state = get_state()

    if request.method != "POST":  # also HEAD
        if current_user():
            return see_other("/")
        err = (request.args.get("err") or "").strip()
        return Response(render_login_page(err, settings=svc.settings, db=svc.db), mimetype="text/html")

    ip = client_ip()[:64]
    now = time.time()
    username = (request.form.get("username") or "").strip().lower()
    name_key = username[:64]
    with state.state_lock:
        # A username guessed from many addresses gets fewer tries per address. It is never closed to
        # everyone, so a stranger can't lock the real user out.
        busy = recent_failures(state.failed_usernames, name_key, now) >= LOGIN_USERNAME_BUSY
        limit = LOGIN_MAX_PER_IP_WHEN_BUSY if busy else LOGIN_MAX_PER_IP
        too_many = recent_failures(state.failed_logins, ip, now) >= limit
    if too_many:
        return see_other("/login?err=Te+veel+mislukte+pogingen.+Wacht+10+minuten.")

    password = request.form.get("password") or ""
    user = svc.db.authenticate_user(username, password)
    if not user:
        with state.state_lock:
            add_failure(state.failed_logins, ip, now)
            add_failure(state.failed_usernames, name_key, now)
        return see_other("/login?err=Ongeldige+gebruikersnaam+of+wachtwoord.")

    athlete = svc.db.get_athlete(user["athlete_id"])
    if athlete and not athlete.active:
        return see_other("/login?err=Dit+account+staat+uit.+Vraag+de+beheerder+om+het+aan+te+zetten.")

    sess_tok = svc.db.create_session(username, ttl_days=30)
    svc.db.delete_session(get_session_token())  # this browser's previous session ends
    resp = see_other(f"/?athlete={user['athlete_id']}")
    resp.set_cookie(
        SESSION_COOKIE,
        sess_tok,
        max_age=30 * 86400,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=is_https(),
    )
    return resp


@auth_bp.post("/logout")
def logout():
    svc = get_service()
    tok = get_session_token()
    svc.db.delete_session(tok)
    resp = see_other("/login")
    resp.set_cookie(
        SESSION_COOKIE,
        "",
        max_age=0,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=is_https(),
    )
    return resp


@auth_bp.post("/actions/change_password")
def change_password():
    user = current_user()
    if not user:
        return see_other("/login")
    aid, _tab, err_resp = resolve_form_athlete(user)
    if err_resp is not None:
        return err_resp

    svc = get_service()
    cur_pw = request.form.get("current_password") or ""
    new_pw = request.form.get("new_password") or ""
    if len(new_pw) < 8:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Nieuw+wachtwoord+moet+minimaal+8+tekens+zijn.")
    if not svc.db.authenticate_user(user["username"], cur_pw):
        return see_other(f"/?athlete={aid}&tab=settings&msg=Huidig+wachtwoord+klopt+niet.")
    svc.db.upsert_user(user["username"], user["athlete_id"], new_pw, is_admin=user["is_admin"])
    svc.db.delete_user_sessions(user["username"], except_token=get_session_token())
    return see_other(f"/?athlete={aid}&tab=settings&msg=Wachtwoord+succesvol+gewijzigd!")
