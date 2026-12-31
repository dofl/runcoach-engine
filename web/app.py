"""Flask application factory for RunCoach Web UI & JSON API."""

from __future__ import annotations

import re
from urllib.parse import quote_plus

from flask import Flask, Response, request
from werkzeug.exceptions import RequestEntityTooLarge

from integrations.garmin_archive import MAX_UPLOAD_BYTES, MB
from service import RunCoachService
from web.routes.api import api_bp
from web.routes.auth import auth_bp
from web.routes.integrations import integrations_bp
from web.routes.plan import plan_bp
from web.routes.routes_api import routes_api_bp
from web.routes.views import views_bp
from web.state import WebAppState, check_csrf_origin, current_user, is_https, see_other

# What still works for a user who must first replace the password given by the admin
_OPEN_WITH_TEMPORARY_PASSWORD = {
    "auth.login", "auth.logout", "auth.new_password",
    "views.health", "views.static_file", "views.service_worker", "views.app_icon_aliases",
}


def create_app(service: RunCoachService | None = None) -> Flask:
    """Create and configure the RunCoach Flask WSGI application."""
    svc = service or RunCoachService()
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # the Garmin archive upload raises it for itself
    app.extensions["runcoach_state"] = WebAppState(svc)

    @app.before_request
    def _enforce_csrf_origin():
        if request.method == "POST":
            if not check_csrf_origin():
                return Response("CSRF origin mismatch", status=403, mimetype="text/plain")
        return None

    @app.before_request
    def _require_own_password():
        if request.endpoint in _OPEN_WITH_TEMPORARY_PASSWORD:
            return None
        user = current_user()
        if not user or not user["must_change_password"]:
            return None
        if request.path.startswith("/api/"):
            return Response(b'{"error":"password_change_required"}', status=403, mimetype="application/json")
        return see_other("/new-password")

    @app.before_request
    def _note_who_acts():
        # So a joint run message goes to the other runner, also when the admin acts on someone's page
        user = current_user() if request.method == "POST" else None
        svc.set_actor(user["athlete_id"] if user else "")

    @app.teardown_request
    def _forget_who_acts(_exc):
        svc.set_actor("")

    @app.after_request
    def _return_to_settings_page(resp: Response) -> Response:
        """Forms on a settings page carry `section`: go back to that page after saving."""
        if request.method != "POST" or resp.status_code != 303 or "tab=" not in resp.headers.get("Location", ""):
            return resp
        try:
            section = request.form.get("section", "")
        except RequestEntityTooLarge:  # the handler below already points to the right page
            return resp
        if section.isalpha() and "section=" not in resp.headers["Location"]:
            resp.headers["Location"] = re.sub(r"tab=\w+", f"tab=settings&section={section}", resp.headers["Location"], count=1)
        return resp

    @app.after_request
    def _apply_security_headers(resp: Response) -> Response:
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        if is_https():
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return resp

    @app.errorhandler(404)
    def _not_found(_err):
        if request.path.startswith("/api/"):
            return Response(b'{"error":"not_found"}', status=404, mimetype="application/json")
        if request.path.startswith("/actions/"):
            return Response("Unknown action", status=404, mimetype="text/plain")
        return Response("Not found", status=404, mimetype="text/plain")

    @app.errorhandler(413)
    def _payload_too_large(_err):
        tips = {
            "/actions/import_strava_archive": "Het bestand is groter dan 50 MB. Pak de zip uit en kies alleen activities.csv.",
            "/actions/import_garmin_archive": f"Het bestand is groter dan {MAX_UPLOAD_BYTES // MB} MB. Pak de zip uit en kies alleen de bestanden die eindigen op summarizedActivities.json.",
        }
        if request.path in tips:
            return see_other(f"/?tab=settings&section=import&msg={quote_plus(tips[request.path])}")
        return Response("Payload too large", status=413, mimetype="text/plain")

    app.register_blueprint(views_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(plan_bp)
    app.register_blueprint(integrations_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(routes_api_bp)
    return app
