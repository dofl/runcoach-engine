"""Authentication & account routes (/login, /logout, own password, and user management by the admin)."""

from __future__ import annotations

import secrets
import time
from urllib.parse import quote_plus

from flask import Blueprint, Response, request

from db import verify_password
from db.auth import TEMPORARY_PASSWORD_DAYS, name_key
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
from web.templating import render_template_str
from web.ui import render_login_page

auth_bp = Blueprint("auth", __name__)

MIN_PASSWORD_LENGTH = 8
_GONE = "Deze gebruiker bestaat niet meer. Ververs de pagina."


def _password_page(**context) -> Response:
    resp = Response(render_template_str("password.html", min_length=MIN_PASSWORD_LENGTH, **context), mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _name_of(user: dict) -> str:
    athlete = get_service().db.get_athlete(user["athlete_id"])
    return athlete.name if athlete else ""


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
    login_name = (request.form.get("username") or "")[:200]
    accounts = svc.db.login_accounts(login_name)
    # One count per person, so their name and an older username don't each get their own tries
    limit_key = (f"id:{accounts[0]['athlete_id']}" if accounts else name_key(login_name))[:64]
    with state.state_lock:
        # A username guessed from many addresses gets fewer tries per address. It is never closed to
        # everyone, so a stranger can't lock the real user out.
        busy = recent_failures(state.failed_usernames, limit_key, now) >= LOGIN_USERNAME_BUSY
        limit = LOGIN_MAX_PER_IP_WHEN_BUSY if busy else LOGIN_MAX_PER_IP
        too_many = recent_failures(state.failed_logins, ip, now) >= limit
    if too_many:
        return see_other("/login?err=Te+veel+mislukte+pogingen.+Wacht+10+minuten.")

    password = request.form.get("password") or ""
    user = svc.db.authenticate_login(login_name, password)
    if not user:
        with state.state_lock:
            add_failure(state.failed_logins, ip, now)
            add_failure(state.failed_usernames, limit_key, now)
        return see_other("/login?err=Ongeldige+naam+of+wachtwoord.")

    athlete = svc.db.get_athlete(user["athlete_id"])
    if athlete and not athlete.active:
        return see_other("/login?err=Dit+account+staat+uit.+Vraag+de+beheerder+om+het+aan+te+zetten.")

    if user["expired"]:
        return see_other("/login?err=Dit+wachtwoord+is+verlopen.+Vraag+de+beheerder+om+een+nieuw+wachtwoord.")

    sess_tok = svc.db.create_session(user["username"], ttl_days=30, password_hash=user["password_hash"])
    if not sess_tok:  # the admin changed this login at the same moment
        return see_other("/login?err=Ongeldige+naam+of+wachtwoord.")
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
    if len(new_pw) < MIN_PASSWORD_LENGTH:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Nieuw+wachtwoord+moet+minimaal+8+tekens+zijn.")
    account = svc.db.authenticate_user(user["username"], cur_pw)
    if not account or not svc.db.change_password(account, new_pw, keep_session=get_session_token()):
        return see_other(f"/?athlete={aid}&tab=settings&msg=Huidig+wachtwoord+klopt+niet.")
    return see_other(f"/?athlete={aid}&tab=settings&msg=Wachtwoord+succesvol+gewijzigd!")


@auth_bp.route("/new-password", methods=["GET", "POST"])
def new_password():
    """Replace a password given by the admin. Nothing else works until this is done (see web/app.py)."""
    user = current_user()
    if not user:
        return see_other("/login")
    if not user["must_change_password"]:
        return see_other("/")
    if request.method != "POST":  # also HEAD
        return _password_page(username=_name_of(user))

    svc = get_service()
    new_pw = request.form.get("new_password") or ""
    account = svc.db.get_user(user["username"])
    error = ""
    if len(new_pw) < MIN_PASSWORD_LENGTH:
        error = f"Je wachtwoord moet minimaal {MIN_PASSWORD_LENGTH} tekens hebben."
    elif new_pw != request.form.get("repeat_password"):
        error = "De twee wachtwoorden zijn niet gelijk."
    elif account and verify_password(new_pw, account["password_hash"]):
        error = "Dit is het wachtwoord dat je kreeg. Kies een ander wachtwoord."
    if error:
        return _password_page(username=_name_of(user), error_msg=error)
    if not account or not svc.db.change_password(account, new_pw, keep_session=get_session_token()):
        return see_other("/login")  # the admin changed this login at the same moment
    return see_other(f"/?athlete={user['athlete_id']}&tab=plan&msg=Je+eigen+wachtwoord+is+opgeslagen.")


def _admin_action() -> tuple[dict, Response | None]:
    user = current_user()
    if not user:
        return {}, see_other("/login")
    if not user["is_admin"]:
        return user, Response("Forbidden", status=403, mimetype="text/plain")
    return user, None


def _back_to_users(user: dict, msg: str) -> Response:
    return see_other(f"/?athlete={user['athlete_id']}&tab=settings&section=admin&msg={quote_plus(msg)}")


@auth_bp.post("/actions/user_add")
def user_add():
    """Admin: add a user and show the first password once."""
    user, err = _admin_action()
    if err is not None:
        return err
    svc = get_service()
    try:
        athlete = svc.add_runner(request.form.get("name") or "")
    except ValueError as exc:
        return _back_to_users(user, str(exc))
    return _first_password(user, athlete)


@auth_bp.post("/actions/user_password")
def user_password():
    """Admin: give another user a new password. It is only in this response: not in a URL, log or cache."""
    user, err = _admin_action()
    if err is not None:
        return err
    svc = get_service()
    athlete = svc.db.get_athlete(request.form.get("runner_id") or "")
    if not athlete:
        return _back_to_users(user, _GONE)
    if athlete.athlete_id == user["athlete_id"]:
        return _back_to_users(user, "Je eigen wachtwoord wijzig je bij Account.")
    return _first_password(user, athlete)


def _first_password(user: dict, athlete) -> Response:
    svc = get_service()
    accounts = [u["username"] for u in svc.db.list_users() if u["athlete_id"] == athlete.athlete_id]
    if not accounts:  # a runner without any account yet
        # A new random username: an existing one may be somebody else's account
        accounts = [f"u{secrets.token_hex(5)}"]
        svc.db.upsert_user(accounts[0], athlete.athlete_id, secrets.token_urlsafe(24))
    password = svc.db.give_temporary_password(accounts[0])
    if not password:  # deleted at the same moment
        return _back_to_users(user, _GONE)
    return _password_page(
        password=password,
        days=TEMPORARY_PASSWORD_DAYS,
        name=athlete.name,
        active=athlete.active,
        back_url=f"/?athlete={user['athlete_id']}&tab=settings&section=admin",
    )
