"""Authentication dependencies for the JSON API."""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User
from app.permissions import can_review_deleted, is_admin, is_owner
from app.security import InvalidTokenError, csrf_matches, decode_access_token

bearer = HTTPBearer(auto_error=False)


def resolve_user(
    request: Request,
    db: Session,
    credentials: HTTPAuthorizationCredentials | None,
) -> User | None:
    token = None
    if credentials is not None and credentials.scheme.lower() == "bearer":
        token = credentials.credentials
    if not token:
        token = request.cookies.get(request.app.state.settings.cookie_name)
    if not token:
        return None
    try:
        payload = decode_access_token(token, request.app.state.settings)
    except InvalidTokenError:
        return None
    user = db.get(User, str(payload.get("sub", "")))
    if user is None or not user.is_active:
        return None
    claim = payload.get("tv")
    # bool is an int subclass; reject it so `true` cannot match version 1.
    if not isinstance(claim, int) or isinstance(claim, bool) or claim != user.token_version:
        return None
    return user


SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}
CSRF_EXEMPT_PATHS = {"/login", "/api/auth/login"}
CSRF_HEADER = "x-csrf-token"
CSRF_FORM_FIELD = "csrf_token"
# Upload routes where parsing the whole body before a size check is unsafe.
IMPORT_UPLOAD_PATHS = frozenset(
    {
        "/import",
        "/import/legacy",
        "/imports/new",
        "/api/voters/import.csv",
        "/api/voters/import.xlsx",
    }
)


def _bearer_credentials(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return None


def _valid_bearer_no_session(request: Request) -> bool:
    """True when auth is a valid active bearer and no session cookie is present.

    Reuses ``resolve_user`` rules: token must decode, user must exist and be active,
    and ``tv`` must match ``token_version``.
    """
    settings = request.app.state.settings
    if request.cookies.get(settings.cookie_name):
        return False
    token = _bearer_credentials(request)
    if not token:
        return False
    try:
        payload = decode_access_token(token, settings)
    except InvalidTokenError:
        return False
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        user = db.get(User, str(payload.get("sub", "")))
        if user is None or not user.is_active:
            return False
        claim = payload.get("tv")
        if not isinstance(claim, int) or isinstance(claim, bool) or claim != user.token_version:
            return False
        return True
    finally:
        db.close()


def import_body_too_large(request: Request) -> bool:
    """True when Content-Length already exceeds the import upload budget (+ multipart overhead)."""
    from app.constants import IMPORT_BYTE_LIMIT
    from app.services.voter_imports.constants import MULTIPART_OVERHEAD

    if request.method not in {"POST", "PUT", "PATCH"}:
        return False
    path = request.url.path
    if path not in IMPORT_UPLOAD_PATHS:
        return False
    raw = request.headers.get("content-length")
    if raw is None:
        return False
    try:
        return int(raw) > IMPORT_BYTE_LIMIT + MULTIPART_OVERHEAD
    except ValueError:
        return True


async def csrf_guard(request: Request) -> None:
    """Reject cookie-authenticated unsafe requests that lack the session's CSRF token.

    Size checks on import upload paths run first. CSRF is skipped only when the request
    authenticates with a **valid** bearer token and carries **no** session cookie (API
    clients). A bearer header alongside a session cookie still requires CSRF.

    The token is read from the X-CSRF-Token header or the csrf_token form field.
    """
    if request.method in SAFE_METHODS or request.url.path in CSRF_EXEMPT_PATHS:
        return
    if import_body_too_large(request):
        raise HTTPException(status_code=413, detail="Upload larger than 5 MB")
    if _valid_bearer_no_session(request):
        return
    settings = request.app.state.settings
    session_token = request.cookies.get(settings.cookie_name)
    if not session_token:
        return
    supplied = request.headers.get(CSRF_HEADER)
    if not supplied:
        content_type = request.headers.get("content-type", "").lower()
        if content_type.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            form = await request.form()
            value = form.get(CSRF_FORM_FIELD)
            supplied = value if isinstance(value, str) else None
    if not csrf_matches(session_token, supplied, settings):
        raise HTTPException(status_code=403, detail="CSRF token missing or invalid")


PASSWORD_CHANGE_REQUIRED = "password_change_required"


def require_session_user(
    request: Request,
    db: Session = Depends(get_db),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> User:
    """Authenticated user, even when a password change is still pending."""
    user = resolve_user(request, db, credentials)
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def require_user(user: User = Depends(require_session_user)) -> User:
    """Authenticated user whose password is not flagged for a forced change."""
    if user.must_change_password:
        raise HTTPException(
            status_code=403,
            detail={
                "code": PASSWORD_CHANGE_REQUIRED,
                "message": "Password change required. POST /api/auth/change-password first.",
            },
        )
    return user


def require_manager(user: User = Depends(require_user)) -> User:
    """Manager or admin: review of soft-deleted voters, restore and hard delete."""
    if not can_review_deleted(user):
        raise HTTPException(status_code=403, detail="Manager or admin role required")
    return user


def require_admin(user: User = Depends(require_user)) -> User:
    if not is_admin(user):
        raise HTTPException(status_code=403, detail="Admin role required")
    return user


def require_owner(user: User = Depends(require_admin)) -> User:
    if not is_owner(user):
        raise HTTPException(status_code=403, detail="Owner role required")
    return user


def source_for(user: User) -> str:
    return f"web:{user.username}"[:64]
