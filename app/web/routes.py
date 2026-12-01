"""HTML pages. They call the same services as the JSON API."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.config import ROOT
from app.constants import (
    BULK_EDIT_FIELDS,
    DATA_FIELDS,
    IMPORT_BYTE_LIMIT,
    LABEL_BY_FIELD,
    PARTIES,
    SEARCH_FILTER_FIELDS,
    USER_EDITABLE_FIELDS,
    VOTER_COLUMNS,
)
from app.database import get_db
from app.deps import resolve_user, source_for
from app.errors import ServiceError
from app.schemas import PasswordChange, ResetPassword, UserCreate, VoterSearch, VoterWrite
from app.security import create_access_token
from app.services.impex import (
    ImportRejected,
    oversize_message,
    sample_xlsx_bytes,
    voters_to_csv,
    voters_to_xlsx,
)
from app.services.login import (
    INVALID_LOGIN_MESSAGE,
    LoginThrottled,
    attempt_login,
    guarded_change_password,
)
from app.permissions import (
    can_edit_all_fields,
    can_import,
    can_hard_delete,
    can_manage_accounts,
    can_restore,
    can_review_deleted,
    can_soft_delete,
    is_admin,
    needs_voter_approval,
)
from app.services import approvals as approval_svc
from app.services.bulk import (
    bulk_delete_voters,
    bulk_edit_voters,
    bulk_hard_delete_voters,
    normalize_ids,
)
from app.services.master_bulk import check_delete, key_names, rename_values, usage_counts
from app.services.master_data import ENTITIES, build_master_table, tab_list
from app.services.reports import build_report
from app.services.users import create_user, delete_user, list_users, reset_user_password
from app.services.voters import (
    check_hard_deletable,
    create_voter,
    export_voters,
    get_active,
    hard_delete,
    is_unrecoverable_soft_delete,
    list_deleted,
    load_any,
    replace_voter,
    restore,
    search_voters,
    soft_delete,
)
from app.validation import local_label
from app.services.voters import VOTER_ID_LOCKED_MESSAGE
from app.web.nav import COMING_SOON_PAGES, MANAGER, can_see
from app.web.templates import render

router = APIRouter()

DEFAULT_MASTER_TAB = "constituency"


class LoginRequired(Exception):
    def __init__(self, next_path: str) -> None:
        self.next_path = next_path


def safe_next(value: str | None) -> str:
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/voters"
    return value


class PasswordChangeRequired(Exception):
    """Raised for a signed-in web user whose password must be changed first."""


def web_session_user(request: Request, db: Session = Depends(get_db)):
    """Signed-in user, even when a password change is pending."""
    user = resolve_user(request, db, None)
    if user is None:
        raise LoginRequired(request.url.path)
    return user


def web_user(user=Depends(web_session_user)):
    if user.must_change_password:
        raise PasswordChangeRequired()
    return user


def _form_errors(exc: ValidationError) -> list[str]:
    lines = []
    for err in exc.errors():
        loc = err.get("loc") or ()
        field = str(loc[-1]) if loc else "form"
        label = LABEL_BY_FIELD.get(field, field.replace("_", " ").capitalize())
        message = err["msg"]
        if err.get("type") == "string_too_short":
            message = f"must be at least {(err.get('ctx') or {}).get('min_length', 1)} characters"
        prefix = "Value error, "
        if message.startswith(prefix):
            message = message[len(prefix) :]
        lines.append(f"{label}: {message}")
    return lines


def _voter_form(form) -> dict:
    return {field: str(form.get(field) or "") for field in DATA_FIELDS}


def _stored_values(voter) -> dict:
    """The saved row as form strings. Local shows as Local / Non-Local."""
    values = {
        field: getattr(voter, field) if getattr(voter, field) is not None else ""
        for field in DATA_FIELDS
    }
    values["is_local"] = local_label(voter.is_local)
    return values


def _set_cookie(response: Response, request: Request, user) -> None:
    settings = request.app.state.settings
    token = create_access_token(user, settings)
    response.set_cookie(
        settings.cookie_name,
        token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=settings.jwt_expire_minutes * 60,
        path="/",
    )


@router.get("/")
def home(request: Request, db: Session = Depends(get_db)):
    user = resolve_user(request, db, None)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse(_landing(user), status_code=303)


def _landing(user, nxt: str = "/voters") -> str:
    """Where a signed-in user may go: the password gate comes before any other page."""
    return "/change-password" if user.must_change_password else nxt


@router.get("/login")
def login_form(request: Request, db: Session = Depends(get_db)):
    user = resolve_user(request, db, None)
    if user is not None:
        return RedirectResponse(
            _landing(user, safe_next(request.query_params.get("next"))), status_code=303
        )
    return render(
        request,
        "login.html",
        {"next": safe_next(request.query_params.get("next")), "error": None},
    )


@router.post("/login")
async def login_submit(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    username = str(form.get("username") or "")
    password = str(form.get("password") or "")
    nxt = safe_next(str(form.get("next") or ""))
    try:
        user = attempt_login(db, request, username, password)
    except LoginThrottled as exc:
        blocked = render(
            request,
            "login.html",
            {"next": nxt, "error": "Too many failed attempts. Try again later."},
            status_code=429,
        )
        blocked.headers["Retry-After"] = str(exc.retry_after)
        return blocked
    if user is None:
        return render(
            request,
            "login.html",
            {"next": nxt, "error": INVALID_LOGIN_MESSAGE},
            status_code=401,
        )
    response = RedirectResponse(_landing(user, nxt), status_code=303)
    _set_cookie(response, request, user)
    return response


def _change_password_page(request: Request, user, errors: list[str], status_code: int = 200):
    return render(
        request,
        "change_password.html",
        {"user": user, "errors": errors, "forced": user.must_change_password},
        status_code=status_code,
    )


@router.get("/change-password")
def change_password_form(request: Request, user=Depends(web_session_user)):
    return _change_password_page(request, user, [])


@router.post("/change-password")
async def change_password_submit(
    request: Request, db: Session = Depends(get_db), user=Depends(web_session_user)
):
    form = await request.form()
    try:
        body = PasswordChange.model_validate(
            {
                "current_password": str(form.get("current_password") or ""),
                "new_password": str(form.get("new_password") or ""),
            }
        )
    except ValidationError as exc:
        return _change_password_page(request, user, _form_errors(exc), 400)
    try:
        updated = guarded_change_password(
            db, request, user, body.current_password, body.new_password
        )
    except LoginThrottled as exc:
        blocked = _change_password_page(
            request, user, ["Too many failed attempts. Try again later."], 429
        )
        blocked.headers["Retry-After"] = str(exc.retry_after)
        return blocked
    except ServiceError as exc:
        return _change_password_page(request, user, [exc.message], exc.status_code)
    # Every earlier token was revoked by the change; keep this browser signed in.
    response = RedirectResponse("/voters", status_code=303)
    _set_cookie(response, request, updated)
    return response


@router.post("/logout")
def logout(request: Request):
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(request.app.state.settings.cookie_name, path="/")
    return response


ADMIN_ONLY_PAGE_MESSAGE = "That page is for administrators."
MANAGER_PAGE_MESSAGE = "That page is for managers and administrators."
NO_ACCESS_PAGE_MESSAGE = "Your role cannot open that page."


def _forbidden(request: Request, user, message: str = ADMIN_ONLY_PAGE_MESSAGE):
    """403 page. Admin-only pages keep the default wording; manager pages pass MANAGER_PAGE_MESSAGE."""
    return render(request, "403.html", {"user": user, "message": message}, status_code=403)


def _forbidden_manager(request: Request, user):
    return _forbidden(request, user, MANAGER_PAGE_MESSAGE)


def _search_from_form(form) -> VoterSearch:
    """Read filters from a posted form. Blank fields are dropped."""
    keys = (*SEARCH_FILTER_FIELDS, "page", "page_size")
    values = {key: str(form.get(key)) for key in keys if form.get(key) not in (None, "")}
    return VoterSearch.model_validate(values)


def _filter_values(query: VoterSearch) -> dict[str, str]:
    """Active filters, for hidden inputs on the pager and export forms."""
    return {
        key: str(getattr(query, key))
        for key in SEARCH_FILTER_FIELDS
        if getattr(query, key) not in (None, "")
    }


def _render_list(request: Request, db: Session, user, query: VoterSearch):
    rows, total = search_voters(db, query)
    return render(
        request,
        "voters/list.html",
        {
            "user": user,
            "voters": rows,
            "total": total,
            "query": query,
            "error": None,
            "filter_values": _filter_values(query),
            "parties": PARTIES,
        },
    )


def _list_error(request: Request, user, exc: ValidationError):
    return render(
        request,
        "voters/list.html",
        {
            "user": user,
            "voters": [],
            "total": 0,
            "query": VoterSearch(),
            "error": _form_errors(exc)[0],
            "filter_values": {},
            "parties": PARTIES,
        },
        status_code=422,
    )


@router.get("/voters")
def voter_list(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    # Filters are never read from the URL; only pagination is.
    paging = {key: value for key, value in request.query_params.items() if key in {"page", "page_size"}}
    try:
        query = VoterSearch.model_validate(paging)
    except ValidationError as exc:
        return _list_error(request, user, exc)
    return _render_list(request, db, user, query)


@router.post("/voters/search")
async def voter_search(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    form = await request.form()
    try:
        query = _search_from_form(form)
    except ValidationError as exc:
        return _list_error(request, user, exc)
    return _render_list(request, db, user, query)


@router.post("/voters/export.csv")
async def export_csv_form(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    if not is_admin(user):
        return _forbidden(request, user)
    form = await request.form()
    try:
        query = _search_from_form(form)
    except ValidationError as exc:
        return _list_error(request, user, exc)
    payload = voters_to_csv(export_voters(db, query)).encode("utf-8-sig")
    return Response(
        content=payload,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="nathavaram-voters.csv"'},
    )


@router.post("/voters/export.xlsx")
async def export_xlsx_form(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    if not is_admin(user):
        return _forbidden(request, user)
    form = await request.form()
    try:
        query = _search_from_form(form)
    except ValidationError as exc:
        return _list_error(request, user, exc)
    return Response(
        content=voters_to_xlsx(export_voters(db, query)),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="nathavaram-voters.xlsx"'},
    )


@router.get("/voters/new")
def new_voter_form(request: Request, user=Depends(web_user)):
    return render(
        request,
        "voters/form.html",
        {"user": user, "voter": None, "errors": [], "values": {}},
    )


def _detail_rows(voter) -> list[tuple[str, object]]:
    """Every voter field as (label, value), in the same order as the list and edit form."""
    return [
        (label, local_label(voter.is_local) if field == "is_local" else getattr(voter, field))
        for field, label in VOTER_COLUMNS
    ]


DELETED_NOTICES = {
    "restored": "Voter restored to the active list with every field as it was.",
    "hard": "Personal data permanently removed. The row stays only as a sync marker.",
}


def _deleted_page(request: Request, db: Session, user, query: VoterSearch, error=None, status_code=200):
    rows, total = list_deleted(db, query)
    done = request.query_params.get("done", "")
    notice = DELETED_NOTICES.get(done, "")
    if done == "hard_bulk":
        notice = f"Permanently removed {request.query_params.get('n', '0')} voter(s)."
    return render(
        request,
        "voters/deleted.html",
        {
            "user": user,
            "voters": rows,
            "unrecoverable_ids": {row.voter_id for row in rows if is_unrecoverable_soft_delete(row)},
            "total": total,
            "query": query,
            "error": error,
            "notice": notice,
        },
        status_code=status_code,
    )


# Registered before /voters/{voter_id} so that "deleted" is never read as a VoterId.
@router.get("/voters/deleted")
def deleted_voters_page(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    if not can_review_deleted(user):
        return _forbidden_manager(request, user)
    paging = {k: v for k, v in request.query_params.items() if k in {"page", "page_size"}}
    try:
        query = VoterSearch.model_validate(paging)
    except ValidationError as exc:
        return _deleted_page(request, db, user, VoterSearch(), error=_form_errors(exc)[0], status_code=422)
    return _deleted_page(request, db, user, query)


@router.post("/voters/deleted/bulk-hard-delete")
async def bulk_hard_delete_submit(
    request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    """Step 1 shows the count and warns; only a second post with confirm=yes removes data."""
    if not can_hard_delete(user):
        return _forbidden_manager(request, user)
    form = await request.form()
    try:
        ids = normalize_ids(_selected_ids(form))
    except ServiceError:
        return RedirectResponse("/voters/deleted?done=none", status_code=303)
    if form.get("confirm") != "yes":
        return render(
            request,
            "voters/bulk_hard_delete.html",
            {"user": user, "voter_ids": ids, "error": None},
        )
    try:
        count = bulk_hard_delete_voters(db, ids, source_for(user), confirm=True)
    except ServiceError as exc:
        return render(
            request,
            "voters/bulk_hard_delete.html",
            {"user": user, "voter_ids": ids, "error": exc.message},
            status_code=exc.status_code,
        )
    return RedirectResponse(f"/voters/deleted?done=hard_bulk&n={count}", status_code=303)


@router.get("/voters/{voter_id}/hard-delete")
def hard_delete_confirm(
    voter_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    if not can_hard_delete(user):
        return _forbidden_manager(request, user)
    try:
        voter = load_any(db, voter_id)
    except ServiceError:
        return render(request, "404.html", {"user": user}, status_code=404)
    try:
        check_hard_deletable(voter)
    except ServiceError as exc:
        return render(
            request,
            "voters/hard_delete.html",
            {"user": user, "voter": voter, "error": exc.message},
            status_code=exc.status_code,
        )
    return render(request, "voters/hard_delete.html", {"user": user, "voter": voter, "error": None})


@router.post("/voters/{voter_id}/hard-delete")
async def hard_delete_submit(
    voter_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    if not can_hard_delete(user):
        return _forbidden_manager(request, user)
    form = await request.form()
    if form.get("confirm") != "yes":
        return RedirectResponse(f"/voters/{voter_id}/hard-delete", status_code=303)
    try:
        hard_delete(db, voter_id, source_for(user))
    except ServiceError:
        return RedirectResponse("/voters/deleted", status_code=303)
    return RedirectResponse("/voters/deleted?done=hard", status_code=303)


@router.post("/voters/{voter_id}/restore")
async def restore_submit(
    voter_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    if not can_restore(user):
        return _forbidden_manager(request, user)
    try:
        restore(db, voter_id, source_for(user))
    except ServiceError as exc:
        return _deleted_page(
            request, db, user, VoterSearch(), error=exc.message, status_code=exc.status_code
        )
    return RedirectResponse("/voters/deleted?done=restored", status_code=303)


# Registered after /voters/new so that "new" is never read as a VoterId.
@router.get("/voters/{voter_id}")
def voter_details(
    voter_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    try:
        voter = get_active(db, voter_id)
    except ServiceError:
        return render(request, "404.html", {"user": user}, status_code=404)
    return render(
        request,
        "voters/details.html",
        {"user": user, "voter": voter, "rows": _detail_rows(voter)},
    )


@router.post("/voters/new")
async def new_voter_submit(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    form = await request.form()
    raw = _voter_form(form)
    try:
        data = VoterWrite.model_validate(raw)
    except ValidationError as exc:
        return render(
            request,
            "voters/form.html",
            {"user": user, "voter": None, "errors": _form_errors(exc), "values": raw},
            status_code=400,
        )
    try:
        if needs_voter_approval(user):
            approval_svc.submit_create(db, data, user)
            return RedirectResponse("/my-requests?submitted=1", status_code=303)
        voter = create_voter(db, data, source_for(user), user)
    except ServiceError as exc:
        return render(
            request,
            "voters/form.html",
            {
                "user": user,
                "voter": None,
                "errors": [f"{LABEL_BY_FIELD.get(exc.field or '', 'Form')}: {exc.message}"],
                "values": raw,
            },
            status_code=exc.status_code,
        )
    return RedirectResponse(f"/voters/{voter.voter_id}/edit?saved=1", status_code=303)


@router.get("/voters/{voter_id}/edit")
def edit_voter_form(
    voter_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    try:
        voter = get_active(db, voter_id)
    except ServiceError:
        return render(request, "404.html", {"user": user}, status_code=404)
    values = _stored_values(voter)
    return render(
        request,
        "voters/form.html",
        {
            "user": user,
            "voter": voter,
            "errors": [],
            "values": values,
            "saved": request.query_params.get("saved") == "1",
        },
    )


@router.post("/voters/{voter_id}/edit")
async def edit_voter_submit(
    voter_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    form = await request.form()
    raw = _voter_form(form)
    try:
        voter = get_active(db, voter_id)
    except ServiceError:
        return render(request, "404.html", {"user": user}, status_code=404)
    # The form shows VoterId as plain text and never posts it. A crafted post that
    # carries a different value is refused rather than ignored.
    posted_voter_id = form.get("voter_id")
    if posted_voter_id is not None and str(posted_voter_id).strip() != voter.voter_id:
        return render(
            request,
            "voters/form.html",
            {
                "user": user,
                "voter": voter,
                "errors": [f"VoterId: {VOTER_ID_LOCKED_MESSAGE}"],
                "values": {**raw, "voter_id": voter.voter_id},
            },
            status_code=400,
        )
    raw["voter_id"] = voter.voter_id
    all_fields = can_edit_all_fields(user)
    if not all_fields:
        # Locked fields are rendered read-only (selects are disabled and not posted), so a
        # missing one means "unchanged". A posted value that differs is refused by the service.
        stored = _stored_values(voter)
        for field in DATA_FIELDS:
            if field not in USER_EDITABLE_FIELDS and form.get(field) is None:
                raw[field] = str(stored[field])
    try:
        data = VoterWrite.model_validate(raw)
    except ValidationError as exc:
        return render(
            request,
            "voters/form.html",
            {"user": user, "voter": voter, "errors": _form_errors(exc), "values": raw},
            status_code=400,
        )
    try:
        if needs_voter_approval(user):
            approval_svc.submit_replace(
                db, voter_id, data, user, all_fields=all_fields
            )
            return RedirectResponse("/my-requests?submitted=1", status_code=303)
        replace_voter(db, voter_id, data, source_for(user), all_fields=all_fields)
    except ServiceError as exc:
        return render(
            request,
            "voters/form.html",
            {
                "user": user,
                "voter": voter,
                "errors": [f"{LABEL_BY_FIELD.get(exc.field or '', 'Form')}: {exc.message}"],
                "values": raw,
            },
            status_code=exc.status_code,
        )
    return RedirectResponse(f"/voters/{voter.voter_id}/edit?saved=1", status_code=303)


@router.get("/voters/{voter_id}/delete")
def delete_confirm(
    voter_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    if not can_soft_delete(user):
        return _forbidden(request, user, NO_ACCESS_PAGE_MESSAGE)
    try:
        voter = get_active(db, voter_id)
    except ServiceError:
        return render(request, "404.html", {"user": user}, status_code=404)
    return render(request, "voters/delete.html", {"user": user, "voter": voter})


@router.post("/voters/{voter_id}/delete")
def delete_submit(
    voter_id: str,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    if not can_soft_delete(user):
        return _forbidden(request, user, NO_ACCESS_PAGE_MESSAGE)
    try:
        if needs_voter_approval(user):
            approval_svc.submit_delete(db, voter_id, user)
            return RedirectResponse("/my-requests?submitted=1", status_code=303)
        soft_delete(db, voter_id, source_for(user))
    except ServiceError as exc:
        if needs_voter_approval(user):
            return render(
                request,
                "voters/delete.html",
                {
                    "user": user,
                    "voter": get_active(db, voter_id) if exc.status_code != 404 else None,
                    "error": exc.message,
                },
                status_code=exc.status_code,
            )
        return RedirectResponse("/voters", status_code=303)
    return RedirectResponse("/voters?removed=1", status_code=303)


def _selected_ids(form) -> list[str]:
    return [str(v) for v in form.getlist("voter_ids")]


def _editable_fields_for(user) -> tuple[str, ...]:
    """Bulk-edit choices for this role: every field for admin, USER_EDITABLE_FIELDS otherwise."""
    if can_edit_all_fields(user):
        return BULK_EDIT_FIELDS
    return tuple(f for f in BULK_EDIT_FIELDS if f in USER_EDITABLE_FIELDS)


def _bulk_edit_page(request: Request, user, ids, values, errors, status_code=200):
    return render(
        request,
        "voters/bulk_edit.html",
        {
            "user": user,
            "voter_ids": ids,
            "fields": [(f, LABEL_BY_FIELD[f]) for f in _editable_fields_for(user)],
            "values": values,
            "errors": errors,
        },
        status_code=status_code,
    )


@router.post("/voters/bulk-edit")
async def bulk_edit_submit(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    """Step 1 (no `apply`): show the field chooser. Step 2 (`apply=1`): validate and save.

    Managers and admins apply immediately. Users must edit one voter at a time for approval.
    """
    if needs_voter_approval(user):
        return _forbidden(
            request,
            user,
            "Bulk edit is not available for User / Data Entry. Edit one voter at a time; "
            "each change is submitted for Pending Approval.",
        )
    form = await request.form()
    ids = _selected_ids(form)
    try:
        ids = normalize_ids(ids)
    except ServiceError as exc:
        return RedirectResponse("/voters?bulk=none", status_code=303)
    if form.get("apply") != "1":
        return _bulk_edit_page(request, user, ids, {}, [])
    chosen = {
        f: str(form.get(f"value_{f}") or "") for f in BULK_EDIT_FIELDS if form.get(f"use_{f}")
    }
    try:
        voters = bulk_edit_voters(
            db, ids, chosen, source_for(user), all_fields=can_edit_all_fields(user)
        )
    except ServiceError as exc:
        return _bulk_edit_page(request, user, ids, chosen, [exc.message], exc.status_code)
    return RedirectResponse(f"/voters?bulk=edited&n={len(voters)}", status_code=303)


@router.post("/voters/bulk-delete")
async def bulk_delete_submit(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    """Step 1 shows the count and asks; only a second post with confirm=yes soft deletes."""
    if needs_voter_approval(user):
        return _forbidden(
            request,
            user,
            "Bulk delete is not available for User / Data Entry. Delete one voter at a time; "
            "each request is submitted for Pending Approval.",
        )
    if not can_soft_delete(user):
        return _forbidden(request, user, NO_ACCESS_PAGE_MESSAGE)
    form = await request.form()
    try:
        ids = normalize_ids(_selected_ids(form))
    except ServiceError:
        return RedirectResponse("/voters?bulk=none", status_code=303)
    if form.get("confirm") != "yes":
        return render(request, "voters/bulk_delete.html", {"user": user, "voter_ids": ids, "error": None})
    try:
        count = bulk_delete_voters(db, ids, source_for(user), confirm=True)
    except ServiceError as exc:
        return render(
            request,
            "voters/bulk_delete.html",
            {"user": user, "voter_ids": ids, "error": exc.message},
            status_code=exc.status_code,
        )
    return RedirectResponse(f"/voters?bulk=deleted&n={count}", status_code=303)


def _register_coming_soon_pages() -> None:
    """Stub pages for sidebar entries whose features are not built yet."""
    for path, item in COMING_SOON_PAGES.items():

        def page(request: Request, user=Depends(web_user), item=item):
            if not can_see(user, item):
                message = MANAGER_PAGE_MESSAGE if item.audience == MANAGER else ADMIN_ONLY_PAGE_MESSAGE
                return _forbidden(request, user, message)
            return render(request, "coming_soon.html", {"user": user, "page_title": item.label})

        router.add_api_route(path, page, methods=["GET"], name="soon" + path.replace("/", "_"))


_register_coming_soon_pages()


@router.get("/reports")
def reports(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    return render(request, "reports.html", {"user": user, "report": build_report(db)})


@router.get("/master-data")
def master_data_page(
    request: Request,
    tab: str = DEFAULT_MASTER_TAB,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    if not is_admin(user):
        return _forbidden(request, user)
    if tab not in ENTITIES:
        tab = DEFAULT_MASTER_TAB
    notice = MASTER_NOTICES.get(request.query_params.get("done", ""), "")
    return _master_page(request, db, user, tab, notice=notice)


MASTER_NOTICES = {
    "renamed": "Value replaced on the matching voters.",
    "unused": "Those values are not used by any active voter, so there is nothing to remove.",
}


def _master_page(request, db, user, tab, errors=None, notice="", status_code=200):
    table = build_master_table(db, tab)
    names = key_names(tab) if table.available else ()
    select_values = [json.dumps({k: row[k] for k in names}, sort_keys=True) for row in table.rows]
    return render(
        request,
        "master_data.html",
        {
            "user": user,
            "tabs": tab_list(),
            "active_tab": tab,
            "table": table,
            "select_values": select_values,
            "errors": errors or [],
            "notice": notice,
        },
        status_code=status_code,
    )


def _master_selection(form) -> tuple[str, list]:
    tab = str(form.get("tab") or "")
    items = []
    for raw in form.getlist("rows"):
        try:
            items.append(json.loads(str(raw)))
        except ValueError:
            items.append(None)
    return tab, items


@router.post("/master-data/bulk-edit")
async def master_bulk_edit(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    """Step 1 asks for the new value; `apply=1` replaces it on the matching voters."""
    if not is_admin(user):
        return _forbidden(request, user)
    form = await request.form()
    tab, items = _master_selection(form)
    if tab not in ENTITIES:
        return RedirectResponse(f"/master-data?tab={DEFAULT_MASTER_TAB}", status_code=303)
    try:
        counts = usage_counts(db, tab, items)
    except ServiceError as exc:
        return _master_page(request, db, user, tab, [exc.message], status_code=exc.status_code)
    new_value = str(form.get("new_value") or "")
    page = {
        "user": user,
        "tab": tab,
        "label": build_master_table(db, tab).label,
        "counts": [(item, n) for item, n in counts],
        "raw_rows": [json.dumps(item, sort_keys=True) for item, _ in counts],
        "new_value": new_value,
        "errors": [],
    }
    if form.get("apply") != "1":
        return render(request, "master_bulk_edit.html", page)
    try:
        rename_values(db, tab, items, new_value, source_for(user))
    except ServiceError as exc:
        page["errors"] = [exc.message]
        return render(request, "master_bulk_edit.html", page, status_code=exc.status_code)
    return RedirectResponse(f"/master-data?tab={tab}&done=renamed", status_code=303)


@router.post("/master-data/bulk-delete")
async def master_bulk_delete(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    """Refused with a count while any active voter still uses a selected value."""
    if not is_admin(user):
        return _forbidden(request, user)
    form = await request.form()
    tab, items = _master_selection(form)
    if tab not in ENTITIES:
        return RedirectResponse(f"/master-data?tab={DEFAULT_MASTER_TAB}", status_code=303)
    try:
        check_delete(db, tab, items)
    except ServiceError as exc:
        return _master_page(request, db, user, tab, [exc.message], status_code=exc.status_code)
    return RedirectResponse(f"/master-data?tab={tab}&done=unused", status_code=303)


@router.get("/import/legacy")
def import_form(request: Request, user=Depends(web_user)):
    """Admin-only import entry that still uses the staged Full flow (approval config applies)."""
    if not is_admin(user):
        return _forbidden(request, user)
    return render(request, "import.html", {"user": user, "report": None, "error": None})


@router.post("/import/legacy")
async def import_submit(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    """Honor NATHAVARAM_IMPORT_APPROVAL_FULL: stage when on; insert-only impex when off."""
    from fastapi.responses import RedirectResponse

    from app.services import voter_imports as import_svc
    from app.services.impex import import_upload

    if not is_admin(user):
        return _forbidden(request, user)
    form = await request.form()
    upload = form.get("file")
    if upload is None or not hasattr(upload, "read"):
        return render(
            request,
            "import.html",
            {"user": user, "report": None, "error": "Choose a CSV or Excel (.xlsx) file"},
            status_code=400,
        )
    filename = getattr(upload, "filename", "") or ""
    # Stream with a hard cap (Content-Length already checked in middleware/csrf).
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > IMPORT_BYTE_LIMIT:
            return render(
                request,
                "import.html",
                {"user": user, "report": None, "error": oversize_message(filename)},
                status_code=413,
            )
        chunks.append(chunk)
    content = b"".join(chunks)
    clear_blanks = form.get("clear_blanks") == "on"
    try:
        if import_svc.approval_required(import_svc.TYPE_FULL):
            batch = import_svc.stage_import(
                db,
                user,
                import_type=import_svc.TYPE_FULL,
                filename=filename,
                payload=content,
                source_id=source_for(user),
                clear_blanks=clear_blanks,
            )
            return RedirectResponse(f"/imports/{batch.id}", status_code=303)
        report = import_upload(db, filename, content, source_for(user))
    except ImportRejected as exc:
        return render(
            request,
            "import.html",
            {"user": user, "report": None, "error": exc.message},
            status_code=400,
        )
    except ServiceError as exc:
        return render(
            request,
            "import.html",
            {"user": user, "report": None, "error": exc.message},
            status_code=exc.status_code,
        )
    return render(request, "import.html", {"user": user, "report": report, "error": None})


@router.get("/sample.csv")
def sample_csv(request: Request, user=Depends(web_user)):
    from app.permissions import can_upload_staged_import

    if not (is_admin(user) or can_upload_staged_import(user)):
        return _forbidden(request, user)
    path = ROOT / "sample" / "voters_sample.csv"
    return FileResponse(path, media_type="text/csv; charset=utf-8", filename="voters_sample.csv")


@router.get("/sample.xlsx")
def sample_xlsx(request: Request, user=Depends(web_user)):
    from app.permissions import can_upload_staged_import

    if not (is_admin(user) or can_upload_staged_import(user)):
        return _forbidden(request, user)
    return Response(
        content=sample_xlsx_bytes(ROOT / "sample" / "voters_sample.csv"),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="voters_sample.xlsx"'},
    )


SAVED_MESSAGES = {
    "1": "User created.",
    "reset": "Temporary password set. The user must change it at next sign-in.",
    "deleted": "User deleted.",
}


def _users_page(
    request: Request,
    db: Session,
    user,
    errors: list[str] | None = None,
    saved: str = "",
    status_code: int = 200,
    values: dict | None = None,
):
    return render(
        request,
        "users.html",
        {
            "user": user,
            "users": list_users(db),
            "errors": errors or [],
            "saved_message": SAVED_MESSAGES.get(saved, ""),
            "values": values or {},
        },
        status_code=status_code,
    )


@router.get("/users")
def users_page(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    if not can_manage_accounts(user):
        return _forbidden(request, user)
    return _users_page(request, db, user, saved=request.query_params.get("saved", ""))


@router.post("/users")
async def users_submit(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    if not can_manage_accounts(user):
        return _forbidden(request, user)
    form = await request.form()
    values = {
        "username": str(form.get("username") or ""),
        "password": str(form.get("password") or ""),
        "role": str(form.get("role") or "user"),
    }
    shown = {"username": values["username"], "role": values["role"]}  # never echo the password
    try:
        data = UserCreate.model_validate(values)
    except ValidationError as exc:
        return _users_page(request, db, user, _form_errors(exc), status_code=400, values=shown)
    try:
        create_user(db, data, request.app.state.settings, user)
    except ServiceError as exc:
        return _users_page(request, db, user, [exc.message], status_code=exc.status_code, values=shown)
    return RedirectResponse("/users?saved=1", status_code=303)


@router.post("/users/{user_id}/reset-password")
async def users_reset_password(
    user_id: str, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    if not can_manage_accounts(user):
        return _forbidden(request, user)
    form = await request.form()
    try:
        body = ResetPassword.model_validate({"new_password": str(form.get("new_password") or "")})
    except ValidationError as exc:
        return _users_page(request, db, user, _form_errors(exc), status_code=400)
    try:
        reset_user_password(
            db,
            user,
            user_id,
            body.new_password,
            request.app.state.settings,
            request.app.state.login_throttle,
        )
    except ServiceError as exc:
        return _users_page(request, db, user, [exc.message], status_code=exc.status_code)
    return RedirectResponse("/users?saved=reset", status_code=303)


@router.post("/users/{user_id}/delete")
async def users_delete(
    user_id: str, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    if not can_manage_accounts(user):
        return _forbidden(request, user)
    form = await request.form()
    if form.get("confirm") != "yes":
        return _users_page(request, db, user, ["Confirm the deletion first."], status_code=400)
    try:
        delete_user(db, user, user_id)
    except ServiceError as exc:
        return _users_page(request, db, user, [exc.message], status_code=exc.status_code)
    return RedirectResponse("/users?saved=deleted", status_code=303)
