"""Web UI for staged Full/Partial voter imports under Admin."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.constants import DATA_FIELDS, IMPORT_BYTE_LIMIT, LABEL_BY_FIELD
from app.database import get_db
from app.deps import source_for
from app.errors import ServiceError
from app.permissions import (
    can_review_imports,
    can_rollback_import,
    can_upload_staged_import,
    is_admin,
)
from app.services.impex import ImportRejected, oversize_message
from app.services import voter_imports as import_svc
from app.constants import USER_EDITABLE_FIELDS
from app.permissions import can_edit_all_fields
from app.services.approval_views import mask_field_value
from app.services.issues import mask_issue_mobile
from app.web.routes import web_user
from app.web.templates import render

router = APIRouter(tags=["imports-web"])

SCOPE_FIELDS = import_svc.SCOPE_FIELDS
READ_CHUNK = 64 * 1024
# Fields restricted for non-admins (same edit lock rules as voter form).
_RESTRICTED_FOR_NON_ADMIN = frozenset(DATA_FIELDS) - USER_EDITABLE_FIELDS - {"voter_id"}


def _forbidden(request: Request, user):
    return render(request, "403.html", {"user": user}, status_code=403)


def _error_redirect(batch_id: int, message: str, status: int = 400) -> RedirectResponse:
    return RedirectResponse(
        f"/imports/{batch_id}?error={quote(message)}&code={status}",
        status_code=303,
    )


def _usernames(db: Session, batches) -> dict[str, str]:
    from app.models import User
    from sqlalchemy import select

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


async def _read_upload_limited(upload) -> bytes:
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


def _mask_value_for_user(user, field: str, value):
    if field == "mobile":
        return mask_field_value("mobile", value)
    if not can_edit_all_fields(user) and field in _RESTRICTED_FOR_NON_ADMIN:
        if value is None or value == "":
            return value
        return "••••"
    return value


def _mask_row_json(raw: str | None, user) -> str | None:
    """Mask sensitive fields in staging JSON for display (role-aware)."""
    if not raw:
        return raw
    try:
        data = __import__("json").loads(raw)
    except Exception:
        return raw
    if not isinstance(data, dict):
        return raw
    if data.get("_scrubbed"):
        return raw
    for key, value in list(data.items()):
        if isinstance(value, dict) and {"existing", "imported"} & set(value):
            for nested_key in ("existing", "imported"):
                if nested_key in value:
                    value[nested_key] = _mask_value_for_user(user, key, value[nested_key])
        else:
            data[key] = _mask_value_for_user(user, key, value)
    return __import__("json").dumps(data, ensure_ascii=False, sort_keys=True)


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
    return render(
        request,
        "imports/list.html",
        {
            "user": user,
            "batches": batches,
            "total": total,
            "page": page,
            "pages": pages,
            "status_filter": status,
            "usernames": names,
            "can_review": can_review_imports(user),
            "can_upload": can_upload_staged_import(user),
        },
    )


@router.get("/imports/new")
def import_new_form(request: Request, user=Depends(web_user)):
    if not can_upload_staged_import(user):
        return _forbidden(request, user)
    return render(
        request,
        "imports/upload.html",
        {
            "user": user,
            "error": None,
            "fields": [(f, LABEL_BY_FIELD[f]) for f in DATA_FIELDS if f != "voter_id"],
            "scope_fields": [(f, LABEL_BY_FIELD.get(f, f)) for f in SCOPE_FIELDS],
        },
    )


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
    # clear_blanks applies to both Full and Partial (default off).
    scope_confirmed = form.get("scope_confirmed") == "on"
    explicit_scope = {
        field: str(form.get(f"scope_{field}") or "").strip()
        for field in SCOPE_FIELDS
        if str(form.get(f"scope_{field}") or "").strip()
    }

    ctx = {
        "user": user,
        "error": None,
        "fields": [(f, LABEL_BY_FIELD[f]) for f in DATA_FIELDS if f != "voter_id"],
        "scope_fields": [(f, LABEL_BY_FIELD.get(f, f)) for f in SCOPE_FIELDS],
    }
    if upload is None or not hasattr(upload, "read"):
        ctx["error"] = "Choose a CSV or Excel (.xlsx) file"
        return render(request, "imports/upload.html", ctx, status_code=400)
    filename = getattr(upload, "filename", "") or ""
    try:
        content = await _read_upload_limited(upload)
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
    except ImportRejected as exc:
        status = 413 if "larger than" in exc.message.lower() else 400
        ctx["error"] = exc.message
        return render(request, "imports/upload.html", ctx, status_code=status)
    except ServiceError as exc:
        ctx["error"] = exc.message
        return render(request, "imports/upload.html", ctx, status_code=exc.status_code)
    return RedirectResponse(f"/imports/{batch.id}", status_code=303)


@router.get("/imports/{batch_id}")
def import_detail(
    batch_id: int, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    try:
        batch = import_svc.get_batch(db, batch_id)
        import_svc.ensure_can_view(batch, user)
    except ServiceError as exc:
        if exc.status_code == 404:
            return render(request, "404.html", {"user": user}, status_code=404)
        return _forbidden(request, user)

    from sqlalchemy import select
    from app.models import VoterImportRow

    rows = list(
        db.scalars(
            select(VoterImportRow)
            .where(VoterImportRow.batch_id == batch.id)
            .order_by(VoterImportRow.row_number.asc(), VoterImportRow.id.asc())
            .limit(500)
        ).all()
    )
    # Display-only: mask sensitive fields (do not mutate ORM).
    display_rows = []
    for row in rows:
        display_rows.append(
            {
                "id": row.id,
                "row_number": row.row_number,
                "classification": row.classification,
                "voter_id": row.voter_id,
                "invalid_reason": row.invalid_reason,
                "diff_json": _mask_row_json(row.diff_json, user),
                "row_decision": row.row_decision,
            }
        )
    names = _usernames(db, [batch])
    error = request.query_params.get("error")
    scrubbed = import_svc.is_scrubbed_batch(db, batch)
    skipped = []
    if batch.rollback_skipped_json:
        try:
            skipped = __import__("json").loads(batch.rollback_skipped_json)
        except Exception:
            skipped = []
    return render(
        request,
        "imports/detail.html",
        {
            "user": user,
            "batch": batch,
            "summary": import_svc.batch_summary(batch),
            "rows": display_rows,
            "usernames": names,
            "can_review": can_review_imports(user) and batch.submitted_by != user.id,
            "can_rollback": can_rollback_import(user) and not scrubbed,
            "scrubbed": scrubbed,
            "rollback_skipped": skipped if isinstance(skipped, list) else [],
            "labels": LABEL_BY_FIELD,
            "error": error,
        },
    )


@router.post("/imports/{batch_id}/approve")
async def import_approve(
    batch_id: int, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    form = await request.form()
    note = str(form.get("review_note") or "")
    mark_missing = form.get("mark_missing_inactive") == "on"
    restore_deleted = form.get("restore_deleted") == "on"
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
        )
    except ServiceError as exc:
        return _error_redirect(batch_id, exc.message, exc.status_code)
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
        return _error_redirect(batch_id, exc.message, exc.status_code)
    return RedirectResponse(f"/imports/{batch_id}", status_code=303)


@router.post("/imports/{batch_id}/commit")
async def import_commit(
    batch_id: int, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    try:
        import_svc.commit_batch(db, batch_id, user)
    except ServiceError as exc:
        return _error_redirect(batch_id, exc.message, exc.status_code)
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
        return _error_redirect(batch_id, exc.message, exc.status_code)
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
        return _error_redirect(batch_id, exc.message, exc.status_code)
    return RedirectResponse(f"/imports/{batch_id}", status_code=303)


@router.get("/import")
def legacy_import_redirect(request: Request, user=Depends(web_user)):
    """Keep the old Import entry point working: redirect to staged upload."""
    if is_admin(user) and request.query_params.get("legacy") == "1":
        return RedirectResponse("/import/legacy", status_code=303)
    if can_upload_staged_import(user):
        return RedirectResponse("/imports/new", status_code=303)
    return _forbidden(request, user)


@router.post("/import")
async def legacy_import_post_to_staged(
    request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    """Existing clients POSTing /import land on the staged Full import flow."""
    if not can_upload_staged_import(user):
        return _forbidden(request, user)
    form = await request.form()
    upload = form.get("file")
    ctx = {
        "user": user,
        "error": None,
        "fields": [(f, LABEL_BY_FIELD[f]) for f in DATA_FIELDS if f != "voter_id"],
        "scope_fields": [(f, LABEL_BY_FIELD.get(f, f)) for f in SCOPE_FIELDS],
    }
    if upload is None or not hasattr(upload, "read"):
        ctx["error"] = "Choose a CSV or Excel (.xlsx) file"
        return render(request, "imports/upload.html", ctx, status_code=400)
    filename = getattr(upload, "filename", "") or ""
    try:
        content = await _read_upload_limited(upload)
        batch = import_svc.stage_import(
            db,
            user,
            import_type=import_svc.TYPE_FULL,
            filename=filename,
            payload=content,
            source_id=source_for(user),
        )
    except ImportRejected as exc:
        status = 413 if "larger than" in exc.message.lower() else 400
        ctx["error"] = exc.message
        return render(request, "imports/upload.html", ctx, status_code=status)
    except ServiceError as exc:
        ctx["error"] = exc.message
        return render(request, "imports/upload.html", ctx, status_code=exc.status_code)
    return RedirectResponse(f"/imports/{batch.id}", status_code=303)
