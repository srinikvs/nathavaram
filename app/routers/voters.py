"""Voter CRUD, search, CSV import, and CSV/Excel export.

Roles (see app/permissions.py): any signed-in user may search, create, view, edit
USER_EDITABLE_FIELDS (403 otherwise) and soft delete. A manager also sees and restores deleted
voters and may hard delete them. An admin may edit every field except VoterId. Import, export
and Master Data stay admin-only.

Search filters can carry personal data (mobile, VoterId, caste, free text), so they are
accepted only in a POST body. GET /api/voters takes pagination only.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.constants import IMPORT_BYTE_LIMIT, SEARCH_FILTER_FIELDS
from app.database import get_db
from app.deps import require_admin, require_manager, require_user, source_for
from app.errors import ServiceError
from app.models import User
from app.permissions import can_edit_all_fields, can_soft_delete, needs_voter_approval
from app.schemas import (
    BulkResult,
    BulkVoterDelete,
    BulkVoterEdit,
    BulkVoterHardDelete,
    ChangeRequestPublic,
    DeletedVoterPage,
    ImportReport,
    VoterPage,
    VoterPatch,
    VoterPublic,
    VoterSearch,
    VoterWrite,
)
from app.services import approvals as approval_svc
from app.services.bulk import (
    bulk_delete_voters,
    bulk_edit_voters,
    bulk_hard_delete_voters,
    normalize_ids,
)
from app.services.impex import ImportRejected, detect_upload_kind, voters_to_csv, voters_to_xlsx
from app.services import voter_imports as import_svc
from app.services.voters import (
    create_voter,
    export_voters,
    get_active,
    hard_delete,
    list_deleted,
    restore,
    search_voters,
    soft_delete,
    update_voter,
    deleted_voter_to_public,
    voter_to_public,
)

router = APIRouter(prefix="/api/voters", tags=["voters"])


def _page_only(request: Request) -> VoterSearch:
    """Build a query from the URL. Filters are refused so they never reach access logs."""
    refused = sorted(set(request.query_params) & set(SEARCH_FILTER_FIELDS))
    if refused:
        raise HTTPException(
            status_code=422,
            detail="Search filters are not accepted in the URL. POST them to /api/voters/search.",
        )
    allowed = {key: value for key, value in request.query_params.items() if key in {"page", "page_size"}}
    try:
        return VoterSearch.model_validate(allowed)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors()[0]["msg"]) from exc


def _page(db: Session, query: VoterSearch) -> VoterPage:
    rows, total = search_voters(db, query)
    return VoterPage(
        items=[voter_to_public(row) for row in rows],
        total=total,
        page=query.page,
        page_size=query.page_size,
    )


@router.get("", response_model=VoterPage)
def list_voters(
    request: Request,
    db: Session = Depends(get_db),
    _: User = Depends(require_user),
) -> VoterPage:
    return _page(db, _page_only(request))


@router.post("/search", response_model=VoterPage)
def post_search(
    body: VoterSearch,
    db: Session = Depends(get_db),
    _: User = Depends(require_user),
) -> VoterPage:
    return _page(db, body)


@router.post("")
def post_voter(
    body: VoterWrite,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    try:
        if needs_voter_approval(user):
            row = approval_svc.submit_create(db, body, user)
            data = approval_svc.request_to_public(db, row, viewer=user)
            data["status"] = approval_svc.SUBMIT_STATUS
            data["message"] = approval_svc.SUBMITTED_MESSAGE
            return JSONResponse(
                content=ChangeRequestPublic.model_validate(data).model_dump(),
                status_code=200,
            )
        voter = create_voter(db, body, source_for(user), user)
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return JSONResponse(
        content=voter_to_public(voter).model_dump(),
        status_code=201,
    )


@router.get("/deleted", response_model=DeletedVoterPage)
def list_deleted_voters(
    request: Request,
    db: Session = Depends(get_db),
    _: User = Depends(require_manager),
) -> DeletedVoterPage:
    """Soft-deleted voters that are not hard-deleted yet. Manager and admin only."""
    query = _page_only(request)
    rows, total = list_deleted(db, query)
    return DeletedVoterPage(
        items=[deleted_voter_to_public(row) for row in rows],
        total=total,
        page=query.page,
        page_size=query.page_size,
    )


@router.post("/bulk-edit", response_model=BulkResult)
def post_bulk_edit(
    body: BulkVoterEdit,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
) -> BulkResult:
    if needs_voter_approval(user):
        raise HTTPException(
            status_code=403,
            detail=(
                "Bulk edit is not available for User / Data Entry. Edit one voter at a time; "
                "each change is submitted for Pending Approval."
            ),
        )
    try:
        voters = bulk_edit_voters(
            db,
            body.voter_ids,
            body.values,
            source_for(user),
            all_fields=can_edit_all_fields(user),
        )
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return BulkResult(count=len(voters), voter_ids=[v.voter_id for v in voters])


@router.post("/bulk-delete", response_model=BulkResult)
def post_bulk_delete(
    body: BulkVoterDelete,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
) -> BulkResult:
    """Soft delete for manager/admin. Users must submit a single-voter delete for approval."""
    if not can_soft_delete(user):
        raise HTTPException(status_code=403, detail="Your role cannot delete voters")
    if needs_voter_approval(user):
        raise HTTPException(
            status_code=403,
            detail=(
                "Bulk delete is not available for User / Data Entry. Delete one voter at a time; "
                "each request is submitted for Pending Approval."
            ),
        )
    try:
        ids = normalize_ids(body.voter_ids)
        count = bulk_delete_voters(db, ids, source_for(user), confirm=body.confirm)
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return BulkResult(count=count, voter_ids=ids)


@router.post("/bulk-hard-delete", response_model=BulkResult)
def post_bulk_hard_delete(
    body: BulkVoterHardDelete,
    db: Session = Depends(get_db),
    user: User = Depends(require_manager),
) -> BulkResult:
    """Permanently remove personal data from soft-deleted voters. Manager and admin only."""
    try:
        ids = normalize_ids(body.voter_ids)
        count = bulk_hard_delete_voters(db, ids, source_for(user), confirm=body.confirm)
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return BulkResult(count=count, voter_ids=ids)


@router.post("/export.csv")
def export_csv(
    body: VoterSearch | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
) -> Response:
    payload = voters_to_csv(export_voters(db, body or VoterSearch())).encode("utf-8-sig")
    return Response(
        content=payload,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="nathavaram-voters.csv"'},
    )


@router.post("/export.xlsx")
def export_xlsx(
    body: VoterSearch | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
) -> Response:
    payload = voters_to_xlsx(export_voters(db, body or VoterSearch()))
    return Response(
        content=payload,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="nathavaram-voters.xlsx"'},
    )


def _imported_count(batch) -> int:
    """Count applied/applicable rows; omit deleted_existing unless restore_deleted is set."""
    imported = (batch.count_new or 0) + (batch.count_matched_changed or 0)
    if batch.restore_deleted:
        imported += batch.count_deleted_existing or 0
    return imported


def _stage_api_import(
    db: Session, user: User, *, filename: str, content: bytes
) -> ImportReport | JSONResponse:
    """Stage (and maybe auto-commit) a Full import for API upload paths.

    API import endpoints are **Manager / Super Admin only** (``require_manager``).
    Always ``stage_import`` — never a direct impex write:
    * Gate on → 202 pending (``imported`` omits deleted_existing unless restore).
    * Gate off → auto-commit → 200 ImportReport (self-approval bypass is intentional;
      there is no approval step when the gate is off).
    """
    from sqlalchemy import select

    from app.models import VoterImportRow
    from app.permissions import is_admin
    from app.schemas import ImportErrorItem, ImportReport
    from app.services.voter_imports.constants import (
        GENERIC_USER_REASON_CODES,
        VOTER_ID_NOT_AVAILABLE,
    )

    batch = import_svc.stage_import(
        db,
        user,
        import_type=import_svc.TYPE_FULL,
        filename=filename,
        payload=content,
        source_id=source_for(user),
        clear_blanks=False,
    )
    summary = import_svc.batch_summary(batch)
    imported = _imported_count(batch)
    skipped = (
        (batch.count_invalid or 0)
        + (batch.count_duplicate or 0)
        + (batch.count_conflict or 0)
        + (batch.count_matched_unchanged or 0)
    )
    errors: list[dict] = []
    for row in db.scalars(
        select(VoterImportRow).where(
            VoterImportRow.batch_id == batch.id,
            VoterImportRow.classification.in_(
                [import_svc.CLASS_INVALID, import_svc.CLASS_DUPLICATE]
            ),
        )
    ).all():
        reason = row.invalid_reason or row.classification
        field = None
        message = reason
        # Non-Super-Admin: collapse existence-oracle codes to one generic message.
        code = reason.split(":", 1)[0] if isinstance(reason, str) else reason
        if not is_admin(user) and code in GENERIC_USER_REASON_CODES:
            field = "VoterId"
            message = VOTER_ID_NOT_AVAILABLE
        elif isinstance(reason, str) and reason.startswith("invalid_field:"):
            field = reason.split(":", 1)[1] or None
            message = reason
        elif row.voter_id:
            field = "VoterId"
        errors.append(
            ImportErrorItem(
                row=row.row_number,
                field=field,
                message=message,
            ).model_dump()
        )
    if batch.status == import_svc.STATUS_COMMITTED:
        return ImportReport(
            rows_read=batch.total_rows or 0,
            imported=imported,
            skipped=skipped,
            errors=[ImportErrorItem(**e) for e in errors],
        )
    return JSONResponse(
        {
            "status": batch.status,
            "batch_id": batch.id,
            "detail": "Import staged pending approval",
            "rows_read": batch.total_rows,
            "imported": imported,
            "skipped": skipped,
            "errors": errors,
            **summary,
        },
        status_code=202,
    )


@router.post("/import.csv")
def post_import(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_manager),
):
    from app.deps import import_body_too_large

    if import_body_too_large(request):
        raise HTTPException(status_code=413, detail="CSV larger than 5 MB")
    content = file.file.read(IMPORT_BYTE_LIMIT + 1)
    if len(content) > IMPORT_BYTE_LIMIT:
        raise HTTPException(status_code=413, detail="CSV larger than 5 MB")
    try:
        kind = detect_upload_kind(file.filename or "upload.csv", content)
        if kind != "csv":
            raise HTTPException(
                status_code=415,
                detail="This endpoint accepts CSV only; use /api/voters/import.xlsx for Excel",
            )
        return _stage_api_import(db, user, filename=file.filename or "upload.csv", content=content)
    except ImportRejected as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/import.xlsx")
def post_import_xlsx(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_manager),
):
    from app.deps import import_body_too_large

    if import_body_too_large(request):
        raise HTTPException(status_code=413, detail="Excel file larger than 5 MB")
    content = file.file.read(IMPORT_BYTE_LIMIT + 1)
    if len(content) > IMPORT_BYTE_LIMIT:
        raise HTTPException(status_code=413, detail="Excel file larger than 5 MB")
    try:
        kind = detect_upload_kind(file.filename or "upload.xlsx", content)
        if kind != "xlsx":
            raise HTTPException(
                status_code=415,
                detail="This endpoint accepts Excel (.xlsx) only; use /api/voters/import.csv for CSV",
            )
        return _stage_api_import(
            db, user, filename=file.filename or "upload.xlsx", content=content
        )
    except ImportRejected as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.get("/{voter_id}", response_model=VoterPublic)
def get_voter(
    voter_id: str,
    db: Session = Depends(get_db),
    _: User = Depends(require_user),
) -> VoterPublic:
    try:
        return voter_to_public(get_active(db, voter_id))
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.patch("/{voter_id}")
def patch_voter(
    voter_id: str,
    body: VoterPatch,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    try:
        if needs_voter_approval(user):
            changes = body.model_dump(exclude_unset=True)
            row = approval_svc.submit_update(
                db, voter_id, changes, user, all_fields=can_edit_all_fields(user)
            )
            data = approval_svc.request_to_public(db, row, viewer=user)
            data["status"] = approval_svc.SUBMIT_STATUS
            data["message"] = approval_svc.SUBMITTED_MESSAGE
            return JSONResponse(
                content=ChangeRequestPublic.model_validate(data).model_dump(),
                status_code=200,
            )
        updated = update_voter(
            db, voter_id, body, source_for(user), all_fields=can_edit_all_fields(user)
        )
        return voter_to_public(updated)
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.delete("/{voter_id}")
def delete_voter(
    voter_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    """Soft delete. Managers/admins apply immediately; users submit a pending request."""
    if not can_soft_delete(user):
        raise HTTPException(status_code=403, detail="Your role cannot delete voters")
    try:
        if needs_voter_approval(user):
            row = approval_svc.submit_delete(db, voter_id, user)
            data = approval_svc.request_to_public(db, row, viewer=user)
            data["status"] = approval_svc.SUBMIT_STATUS
            data["message"] = approval_svc.SUBMITTED_MESSAGE
            return JSONResponse(
                content=ChangeRequestPublic.model_validate(data).model_dump(),
                status_code=200,
            )
        return voter_to_public(soft_delete(db, voter_id, source_for(user)))
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/{voter_id}/restore", response_model=VoterPublic)
def restore_voter(
    voter_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_manager),
) -> VoterPublic:
    try:
        return voter_to_public(restore(db, voter_id, source_for(user)))
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/{voter_id}/hard-delete", response_model=VoterPublic)
def hard_delete_voter_route(
    voter_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_manager),
) -> VoterPublic:
    """Permanently remove personal data. Only for soft-deleted voters; the row stays for sync."""
    try:
        return voter_to_public(hard_delete(db, voter_id, source_for(user)))
    except ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
