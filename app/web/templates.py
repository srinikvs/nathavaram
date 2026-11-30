"""Jinja environment shared by the HTML routes."""

from __future__ import annotations

from datetime import timedelta, timezone

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.config import ROOT
from app.constants import GENDERS, PARTIES, USER_EDITABLE_FIELDS
from app.permissions import can_approve_voter_changes, permission_flags
from app.security import csrf_token_for
from app.validation import parse_dt
from app.web.nav import active_path, sections_for

templates = Jinja2Templates(directory=str(ROOT / "app" / "templates"))
IST = timezone(timedelta(hours=5, minutes=30))

templates.env.globals["parties"] = PARTIES
templates.env.globals["genders"] = GENDERS
templates.env.globals["user_editable_fields"] = USER_EDITABLE_FIELDS
templates.env.globals["nav_sections"] = sections_for
templates.env.globals["nav_active_path"] = active_path


def format_ist(value: str | None) -> str:
    if not value:
        return "—"
    moment = parse_dt(value).astimezone(IST)
    return moment.strftime("%d %b %Y, %H:%M IST")


def display(value: object) -> str:
    if value is None or value == "":
        return "—"
    return str(value)


templates.env.filters["ist"] = format_ist
templates.env.filters["display"] = display


def _nav_badges(user) -> dict[str, int]:
    """Pending Approvals count for the sidebar badge (managers/admins only)."""
    if user is None or not can_approve_voter_changes(user):
        return {}
    try:
        from app import database
        from app.services.approvals import pending_count
        from sqlalchemy.exc import SQLAlchemyError

        if database.SessionLocal is None:
            return {}
        db = database.SessionLocal()
        try:
            count = pending_count(db)
        finally:
            db.close()
    except SQLAlchemyError as exc:
        import logging

        logging.getLogger("nathavaram.web").error(
            "nav badge failed operation=pending_count exc_type=%s",
            type(exc).__name__,
        )
        return {}
    except Exception as exc:
        # Badge must never 500 a page (ImportError, unexpected bugs, …).
        import logging

        logging.getLogger("nathavaram.web").error(
            "nav badge failed operation=pending_count exc_type=%s",
            type(exc).__name__,
        )
        return {}
    return {"pending_approvals": count} if count else {}


def render(request: Request, name: str, context: dict, status_code: int = 200):
    settings = request.app.state.settings
    session_token = request.cookies.get(settings.cookie_name)
    csrf_token = csrf_token_for(session_token, settings) if session_token else ""
    perms = permission_flags(context.get("user"))
    user = context.get("user")
    payload = {
        "request": request,
        "csrf_token": csrf_token,
        "perms": perms,
        "nav_badges": context.get("nav_badges") or _nav_badges(user),
        **context,
    }
    # Starlette 0.41 names the request argument first. Fall back for older builds.
    try:
        return templates.TemplateResponse(request, name, payload, status_code=status_code)
    except TypeError:
        return templates.TemplateResponse(name, payload, status_code=status_code)
