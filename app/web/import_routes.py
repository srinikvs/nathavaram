"""Web UI for staged Full/Partial voter imports under Admin."""

from __future__ import annotations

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
from app.web.routes import web_user
from app.web.templates import render

router = APIRouter(tags=["imports-web"])


def _forbidden(request: Request, user):
    return render(request, "403.html", {"user": user}, status_code=403)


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


@router.get("/imports")
def imports_list(request: Request, db: Session = Depends(get_db), user=Depends(web_user)):
    if not can_upload_staged_import(user) and not can_review_imports(user):
        return _forbidden(request, user)
    status = request.query_params.get("status") or None
    batches, total = import_svc.list_batches(db, user, status=status)
    names = _usernames(db, batches)
    return render(
        request,
        "imports/list.html",
        {
            "user": user,
            "batches": batches,
            "total": total,
            "status_filter": status,
            "usernames": names,
            "can_review": can_review_imports(user),
            "can_upload": can_upload_staged_import(user),
            "summaries": [import_svc.batch_summary(b) for b in batches],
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
        # starlette FormData supports getlist
        selected = [v for k, v in form.multi_items() if k == "selected_fields"]
    mode = (form.get("partial_mode") or "all").strip()
    selected_fields = None
    if import_type == import_svc.TYPE_PARTIAL and mode == "selected":
        selected_fields = [str(s) for s in selected]

    ctx = {
        "user": user,
        "error": None,
        "fields": [(f, LABEL_BY_FIELD[f]) for f in DATA_FIELDS if f != "voter_id"],
    }
    if upload is None or not hasattr(upload, "read"):
        ctx["error"] = "Choose a CSV or Excel (.xlsx) file"
        return render(request, "imports/upload.html", ctx, status_code=400)
    filename = getattr(upload, "filename", "") or ""
    content = await upload.read()
    if len(content) > IMPORT_BYTE_LIMIT:
        ctx["error"] = oversize_message(filename)
        return render(request, "imports/upload.html", ctx, status_code=413)
    try:
        batch = import_svc.stage_import(
            db,
            user,
            import_type=import_type,
            filename=filename,
            payload=content,
            source_id=source_for(user),
            clear_blanks=clear_blanks,
            selected_fields=selected_fields,
        )
    except ImportRejected as exc:
        ctx["error"] = exc.message
        return render(request, "imports/upload.html", ctx, status_code=400)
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
    names = _usernames(db, [batch])
    return render(
        request,
        "imports/detail.html",
        {
            "user": user,
            "batch": batch,
            "summary": import_svc.batch_summary(batch),
            "rows": rows,
            "usernames": names,
            "can_review": can_review_imports(user) and batch.submitted_by != user.id,
            "can_rollback": can_rollback_import(user),
            "labels": LABEL_BY_FIELD,
            "error": None,
        },
    )


@router.post("/imports/{batch_id}/approve")
async def import_approve(
    batch_id: int, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    form = await request.form()
    note = str(form.get("review_note") or "")
    mark_missing = form.get("mark_missing_inactive") == "on"
    try:
        import_svc.approve_batch(
            db, batch_id, user, review_note=note, mark_missing_inactive=mark_missing
        )
    except ServiceError as exc:
        return RedirectResponse(
            f"/imports/{batch_id}?error={exc.status_code}", status_code=303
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
    except ServiceError:
        return RedirectResponse(f"/imports/{batch_id}", status_code=303)
    return RedirectResponse(f"/imports/{batch_id}", status_code=303)


@router.post("/imports/{batch_id}/commit")
async def import_commit(
    batch_id: int, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    try:
        import_svc.commit_batch(db, batch_id, user)
    except ServiceError:
        return RedirectResponse(f"/imports/{batch_id}", status_code=303)
    return RedirectResponse(f"/imports/{batch_id}", status_code=303)


@router.post("/imports/{batch_id}/rollback")
async def import_rollback(
    batch_id: int, request: Request, db: Session = Depends(get_db), user=Depends(web_user)
):
    form = await request.form()
    note = str(form.get("review_note") or "")
    try:
        import_svc.rollback_batch(db, batch_id, user, review_note=note)
    except ServiceError:
        return RedirectResponse(f"/imports/{batch_id}", status_code=303)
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
    except ServiceError:
        pass
    return RedirectResponse(f"/imports/{batch_id}", status_code=303)


@router.get("/import")
def legacy_import_redirect(request: Request, user=Depends(web_user)):
    """Keep the old Import entry point: admins can still use legacy direct import
    via /import/legacy; everyone else (and the default) goes to staged imports.
    """
    if is_admin(user) and request.query_params.get("legacy") == "1":
        return RedirectResponse("/import/legacy", status_code=303)
    if can_upload_staged_import(user):
        return RedirectResponse("/imports/new", status_code=303)
    return _forbidden(request, user)
