"""Web UI for staged Full/Partial voter imports under Admin."""

from __future__ import annotations

import json
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.constants import DATA_FIELDS, IMPORT_BYTE_LIMIT, LABEL_BY_FIELD
from app.database import get_db
from app.deps import source_for
from app.errors import ServiceError
from app.models import User, VoterImportRow
from app.permissions import (
    can_review_imports,
    can_rollback_import,
    can_upload_staged_import,
    is_admin,
)
from app.security import sign_flash_message, unsign_flash_message
from app.services import voter_imports as import_svc
from app.services.approval_views import mask_field_value
from app.services.impex import ImportRejected, oversize_message
from app.services.voter_imports.constants import (
    CLASS_DELETED_EXISTING,
    CLASS_INVALID,
    CLASS_MISSING,
    GENERIC_USER_REASON_CODES,
    REASON_SOFT_DELETED,
    VOTER_ID_NOT_AVAILABLE,
    reason_label,
)
from app.web.routes import web_user
from app.web.templates import render

router = APIRouter(tags=["imports-web"])

SCOPE_FIELDS = import_svc.SCOPE_FIELDS
READ_CHUNK = 64 * 1024
FLASH_COOKIE = "import_flash"


def _forbidden(request: Request, user):
    return render(request, "403.html", {"user": user}, status_code=403)


def _flash_redirect(
    request: Request, url: str, message: str, *, cookie_secure: bool = False
) -> RedirectResponse:
    response = RedirectResponse(url, status_code=303)
    signed = sign_flash_message(message, request.app.state.settings)
    response.set_cookie(
        FLASH_COOKIE,
        quote(signed, safe=""),
        max_age=120,
        httponly=True,
        samesite="lax",
        secure=cookie_secure,
        path="/",
    )
    return response


def _pop_flash(request: Request) -> tuple[str | None, bool]:
    """Return (message, should_clear_cookie)."""
    raw = request.cookies.get(FLASH_COOKIE)
    if not raw:
        return None, False
    try:
        decoded = unquote(raw)
    except Exception:
        return None, True
    message = unsign_flash_message(decoded, request.app.state.settings)
    return message, True


def _clear_flash(response) -> None:
    response.delete_cookie(FLASH_COOKIE, path="/")


def _error_redirect(
    request: Request,
    batch_id: int,
    message: str,
    status: int = 400,
    *,
    user=None,
):
    """Surface import action errors. Authz failures are a real 403 (not a 303 flash)."""
    if status == 403:
        return _forbidden(request, user)
    return _flash_redirect(
        request,
        f"/imports/{batch_id}",
        message,
        cookie_secure=bool(request.app.state.settings.cookie_secure),
    )


def _usernames(db: Session, batches) -> dict[str, str]:
    ids = set()
    for b in batches:
        ids.add(b.submitted_by)
        if b.reviewed_by:
            ids.add(b.reviewed_by)
        if b.committed_by:
            ids.add(b.committed_by)
        if b.rolled_back_by:
            ids.add(b.rolled_back_by)
    if not ids:
        return {}
    rows = db.scalars(select(User).where(User.id.in_(ids))).all()
    return {u.id: u.username for u in rows}


async def read_upload_limited(upload) -> bytes:
    """Stream the upload and refuse past IMPORT_BYTE_LIMIT without buffering more."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(READ_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > IMPORT_BYTE_LIMIT:
            raise ImportRejected(oversize_message(getattr(upload, "filename", "") or ""))
        chunks.append(chunk)
    return b"".join(chunks)


def _upload_form_context(user, error: str | None = None) -> dict:
    reviewer = can_review_imports(user)
    return {
        "user": user,
        "error": error,
        "fields": [(f, LABEL_BY_FIELD[f]) for f in DATA_FIELDS if f != "voter_id"],
        "scope_fields": (
            [(f, LABEL_BY_FIELD.get(f, f)) for f in SCOPE_FIELDS] if reviewer else []
        ),
        "can_set_scope": reviewer,
    }


def _render_upload_error(request: Request, user, exc: Exception):
    if isinstance(exc, ImportRejected):
        status = 413 if "larger than" in exc.message.lower() else 400
        return render(
            request,
            "imports/upload.html",
            _upload_form_context(user, exc.message),
            status_code=status,
        )
    if isinstance(exc, ServiceError):
        return render(
            request,
            "imports/upload.html",
            _upload_form_context(user, exc.message),
            status_code=exc.status_code,
        )
    raise exc


def _mask_row_json(raw: str | None) -> str | None:
    """Mask mobile in staging JSON for display.

    Verified: role=user can read full ``VoterPublic`` (including caste, party, name,
    address) via GET /api/voters/{id} and the voter list/detail pages. Import diffs
    therefore show those existing values; only mobile is masked on display (API returns
    full mobile to authorized roles).
    """
    if not raw:
        return raw
    try:
        data = json.loads(raw)
    except Exception:
        return raw
    if not isinstance(data, dict):
        return raw
    if data.get("_scrubbed"):
        return raw
    for key, value in list(data.items()):
        if isinstance(value, dict) and {"existing", "imported"} & set(value):
            for nested_key in ("existing", "imported"):
                if nested_key in value and key == "mobile":
                    value[nested_key] = mask_field_value("mobile", value[nested_key])
        elif key == "mobile":
            data[key] = mask_field_value("mobile", value)
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def _expires_on(batch, settings) -> str | None:
    """ISO date string when a pending/approved batch will auto-expire, or None."""
    if batch.status not in {"pending", "approved"}:
        return None
    from datetime import datetime, timedelta, timezone

    from app.validation import parse_dt

    days = int(getattr(settings, "import_pending_max_days", 30) or 30)
    if days < 1:
        return None
    try:
        submitted = parse_dt(batch.submitted_at)
    except Exception:
        return None
    if submitted.tzinfo is None:
        submitted = submitted.replace(tzinfo=timezone.utc)
    return (submitted + timedelta(days=days)).date().isoformat()


@router.get("/imports")
def imports_list(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    if not can_upload_staged_import(user) and not can_review_imports(user):
        return _forbidden(request, user)
    status = request.query_params.get("status") or None
    try:
        page = max(1, int(request.query_params.get("page") or "1"))
    except ValueError:
        page = 1
    batches, total = import_svc.list_batches(db, user, status=status, page=page)
    names = _usernames(db, batches)
    page_size = 50
    pages = max(1, (total + page_size - 1) // page_size)
    settings = request.app.state.settings
    expiry_by_id = {b.id: _expires_on(b, settings) for b in batches}
    is_reviewer = can_review_imports(user)
    from app.services.voter_imports.queries import filename_for_viewer

    filename_by_id = {
        b.id: filename_for_viewer(b, is_reviewer=is_reviewer) for b in batches
    }
    return render(
        request,
        "imports/list.html",
        {
            "user": user,
            "batches": batches,
            "usernames": names,
            "expiry_by_id": expiry_by_id,
            "filename_by_id": filename_by_id,
            "status_filter": status or "",
            "page": page,
            "pages": pages,
            "total": total,
            "can_upload": can_upload_staged_import(user),
            "can_review": is_reviewer,
        },
    )


@router.get("/imports/new")
def import_new_form(request: Request, user=Depends(web_user)):
    if not can_upload_staged_import(user):
        return _forbidden(request, user)
    return render(request, "imports/upload.html", _upload_form_context(user))


@router.post("/imports/new")
async def import_new_submit(
    request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    if not can_upload_staged_import(user):
        return _forbidden(request, user)
    form = await request.form()
    upload = form.get("file")
    import_type = (form.get("import_type") or "").strip()
    clear_blanks = form.get("clear_blanks") == "on"
    selected = form.getlist("selected_fields") if hasattr(form, "getlist") else []
    if not selected:
        selected = [v for k, v in form.multi_items() if k == "selected_fields"]
    mode = (form.get("partial_mode") or "all").strip()
    selected_fields = None
    if import_type == import_svc.TYPE_PARTIAL and mode == "selected":
        selected_fields = [str(s) for s in selected]
    scope_confirmed = form.get("scope_confirmed") == "on"
    explicit_scope = {
        field: str(form.get(f"scope_{field}") or "").strip()
        for field in SCOPE_FIELDS
        if str(form.get(f"scope_{field}") or "").strip()
    }

    if upload is None or not hasattr(upload, "read"):
        return render(
            request,
            "imports/upload.html",
            _upload_form_context(user, "Choose a CSV or Excel (.xlsx) file"),
            status_code=400,
        )
    filename = getattr(upload, "filename", "") or ""
    try:
        content = await read_upload_limited(upload)
        batch = import_svc.stage_import(
            db,
            user,
            import_type=import_type,
            filename=filename,
            payload=content,
            source_id=source_for(user),
            clear_blanks=clear_blanks,
            selected_fields=selected_fields,
            explicit_scope=explicit_scope or None,
            scope_confirmed=scope_confirmed,
        )
    except (ImportRejected, ServiceError) as exc:
        return _render_upload_error(request, user, exc)
    return RedirectResponse(f"/imports/{batch.id}", status_code=303)


@router.get("/imports/{batch_id}")
def import_detail(
    batch_id: int, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    from sqlalchemy import func

    try:
        batch = import_svc.get_batch(db, batch_id)
        import_svc.ensure_can_view(batch, user)
    except ServiceError as exc:
        if exc.status_code == 404:
            return render(request, "404.html", {"user": user}, status_code=404)
        return _forbidden(request, user)

    try:
        row_page = max(1, int(request.query_params.get("row_page") or "1"))
    except ValueError:
        row_page = 1
    row_page_size = 100
    is_reviewer = can_review_imports(user)
    row_filters = [VoterImportRow.batch_id == batch.id]
    # Missing rows are Manager-only — exclude them from the non-reviewer total.
    if not is_reviewer:
        row_filters.append(VoterImportRow.classification != CLASS_MISSING)
    row_total = int(
        db.scalar(
            select(func.count()).select_from(VoterImportRow).where(*row_filters)
        )
        or 0
    )
    row_pages = max(1, (row_total + row_page_size - 1) // row_page_size)
    rows = list(
        db.scalars(
            select(VoterImportRow)
            .where(*row_filters)
            .order_by(VoterImportRow.row_number.asc(), VoterImportRow.id.asc())
            .offset((row_page - 1) * row_page_size)
            .limit(row_page_size)
        ).all()
    )
    display_rows = []
    for row in rows:
        classification = row.classification
        code = row.invalid_reason
        diff = _mask_row_json(row.diff_json)
        # Below Manager: soft-/hard-deleted / not-found look like get_active() 404.
        if not is_reviewer and (
            classification == CLASS_DELETED_EXISTING
            or (classification == CLASS_INVALID and code in GENERIC_USER_REASON_CODES)
            or code == REASON_SOFT_DELETED
        ):
            classification = CLASS_INVALID
            reason = VOTER_ID_NOT_AVAILABLE
            diff = None
            voter_id = None
        else:
            reason = reason_label(code) if is_reviewer else (
                VOTER_ID_NOT_AVAILABLE if code in GENERIC_USER_REASON_CODES else reason_label(code)
            )
            voter_id = row.voter_id if is_reviewer else (
                None if reason == VOTER_ID_NOT_AVAILABLE else row.voter_id
            )
        display_rows.append(
            {
                "id": row.id,
                "row_number": row.row_number,
                "classification": classification,
                "voter_id": voter_id,
                "invalid_reason": reason,
                "diff_json": diff,
                "row_decision": row.row_decision,
            }
        )
    names = _usernames(db, [batch])
    flash, clear = _pop_flash(request)
    scrubbed = import_svc.is_scrubbed_batch(db, batch)
    skipped = []
    if batch.rollback_skipped_json:
        try:
            skipped = json.loads(batch.rollback_skipped_json)
        except Exception:
            skipped = []
    if not isinstance(skipped, list):
        skipped = []
    # Submitters below Manager: counts + reason codes only (no voter IDs).
    if not is_reviewer:
        skipped = [
            {"reason": item.get("reason"), "row_id": item.get("row_id")}
            for item in skipped
            if isinstance(item, dict)
        ]
    else:
        skipped = [
            {
                **item,
                "reason": reason_label(item.get("reason")) if isinstance(item, dict) else item,
            }
            for item in skipped
        ]
    summary = import_svc.batch_summary(batch, is_reviewer=is_reviewer)
    # Non-managers must not learn soft-delete classification — fold into invalid.
    # Missing counts/IDs are Manager-only.
    if not is_reviewer:
        summary = dict(summary)
        if summary.get("count_deleted_existing"):
            summary["count_invalid"] = (summary.get("count_invalid") or 0) + (
                summary.get("count_deleted_existing") or 0
            )
            summary["count_deleted_existing"] = 0
        summary["count_missing"] = 0
        summary["scope"] = {}
        summary["scope_confirmed"] = False
    display_filename = summary.get("filename") or batch.filename
    response = render(
        request,
        "imports/detail.html",
        {
            "user": user,
            "batch": batch,
            "display_filename": display_filename,
            "summary": summary,
            "rows": display_rows,
            "row_total": row_total,
            "row_page": row_page,
            "row_pages": row_pages,
            "usernames": names,
            "is_reviewer": is_reviewer,
            "can_review": is_reviewer and batch.submitted_by != user.id,
            "can_rollback": can_rollback_import(user) and not scrubbed,
            "scrubbed": scrubbed,
            "rollback_skipped": skipped,
            "rollback_skipped_count": len(skipped),
            "expires_on": _expires_on(batch, request.app.state.settings),
            "labels": LABEL_BY_FIELD,
            "error": flash,
        },
    )
    if clear:
        _clear_flash(response)
    return response


@router.post("/imports/{batch_id}/approve")
async def import_approve(
    batch_id: int, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    form = await request.form()
    note = str(form.get("review_note") or "")
    mark_missing = form.get("mark_missing_inactive") == "on"
    restore_deleted = form.get("restore_deleted") == "on"
    confirm_scope = form.get("confirm_scope") == "on"
    missing_confirm = form.get("missing_confirm_count")
    try:
        missing_count = int(missing_confirm) if missing_confirm not in (None, "") else None
    except ValueError:
        missing_count = -1
    try:
        import_svc.approve_batch(
            db,
            batch_id,
            user,
            review_note=note,
            mark_missing_inactive=mark_missing,
            restore_deleted=restore_deleted,
            missing_confirm_count=missing_count,
            confirm_scope=confirm_scope,
        )
    except ServiceError as exc:
        return _error_redirect(
            request, batch_id, exc.message, exc.status_code, user=user
        )
    return RedirectResponse(f"/imports/{batch_id}", status_code=303)


@router.post("/imports/{batch_id}/reject")
async def import_reject(
    batch_id: int, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    form = await request.form()
    note = str(form.get("review_note") or "")
    try:
        import_svc.reject_batch(db, batch_id, user, review_note=note)
    except ServiceError as exc:
        return _error_redirect(
            request, batch_id, exc.message, exc.status_code, user=user
        )
    return RedirectResponse(f"/imports/{batch_id}", status_code=303)


@router.post("/imports/{batch_id}/commit")
async def import_commit(
    batch_id: int, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    try:
        from app.services.voter_imports.constants import NOT_APPROVED, STATUS_APPROVED
        from app.services.voter_imports.queries import ensure_can_review, get_batch

        batch = get_batch(db, batch_id)
        # Authz before status so non-reviewers still get a real 403.
        ensure_can_review(user, batch)
        if batch.status != STATUS_APPROVED:
            raise ServiceError(NOT_APPROVED, 409, "status")
        import_svc.commit_batch(db, batch_id, user)
    except ServiceError as exc:
        return _error_redirect(
            request, batch_id, exc.message, exc.status_code, user=user
        )
    return RedirectResponse(f"/imports/{batch_id}", status_code=303)


@router.post("/imports/{batch_id}/rollback")
async def import_rollback(
    batch_id: int, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    form = await request.form()
    note = str(form.get("review_note") or "")
    try:
        import_svc.rollback_batch(db, batch_id, user, review_note=note)
    except ServiceError as exc:
        return _error_redirect(
            request, batch_id, exc.message, exc.status_code, user=user
        )
    return RedirectResponse(f"/imports/{batch_id}", status_code=303)


@router.post("/imports/{batch_id}/rows/{row_id}/decision")
async def import_row_decision(
    batch_id: int,
    row_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(web_user),
):
    form = await request.form()
    decision = str(form.get("row_decision") or "")
    try:
        import_svc.set_row_decision(db, batch_id, row_id, user, decision)
    except ServiceError as exc:
        return _error_redirect(
            request, batch_id, exc.message, exc.status_code, user=user
        )
    return RedirectResponse(f"/imports/{batch_id}", status_code=303)


@router.get("/import")
def legacy_import_redirect(request: Request, user=Depends(web_user)):
    """Keep the old Import entry point working: redirect to staged upload."""
    if is_admin(user) and request.query_params.get("legacy") == "1":
        return RedirectResponse("/import/legacy", status_code=303)
    if can_upload_staged_import(user):
        return RedirectResponse("/imports/new", status_code=303)
    return _forbidden(request, user)


async def stage_full_upload(
    request: Request,
    db: Session,
    user,
    *,
    error_template: str = "imports/upload.html",
    error_context: dict | None = None,
    clear_blanks: bool = False,
):
    """Shared Full-import upload handler for ``/import`` and ``/import/legacy``."""
    form = await request.form()
    upload = form.get("file")
    if clear_blanks is False and form.get("clear_blanks") == "on":
        clear_blanks = True
    if upload is None or not hasattr(upload, "read"):
        ctx = error_context or _upload_form_context(
            user, "Choose a CSV or Excel (.xlsx) file"
        )
        if error_template == "import.html":
            ctx = {"user": user, "report": None, "error": "Choose a CSV or Excel (.xlsx) file"}
        return render(request, error_template, ctx, status_code=400)
    filename = getattr(upload, "filename", "") or ""
    try:
        content = await read_upload_limited(upload)
        batch = import_svc.stage_import(
            db,
            user,
            import_type=import_svc.TYPE_FULL,
            filename=filename,
            payload=content,
            source_id=source_for(user),
            clear_blanks=clear_blanks,
        )
    except (ImportRejected, ServiceError) as exc:
        if error_template == "import.html":
            status = 413 if "larger than" in str(getattr(exc, "message", exc)).lower() else (
                getattr(exc, "status_code", 400) or 400
            )
            return render(
                request,
                "import.html",
                {
                    "user": user,
                    "report": None,
                    "error": getattr(exc, "message", str(exc)),
                },
                status_code=status,
            )
        return _render_upload_error(request, user, exc)
    return RedirectResponse(f"/imports/{batch.id}", status_code=303)


@router.post("/import")
async def legacy_import_post_to_staged(
    request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    """Existing clients POSTing /import land on the staged Full import flow."""
    if not can_upload_staged_import(user):
        return _forbidden(request, user)
    return await stage_full_upload(request, db, user)


@router.post("/import/legacy")
async def import_legacy_submit(
    request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    """Admin-only legacy form — same staged Full upload as ``POST /import``."""
    if not is_admin(user):
        return _forbidden(request, user)
    return await stage_full_upload(
        request, db, user, error_template="import.html", clear_blanks=False
    )
