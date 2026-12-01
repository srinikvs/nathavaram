"""Batch listing and access checks."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, load_settings
from app.errors import ServiceError
from app.models import User, VoterImportBatch
from app.permissions import can_review_imports, can_upload_staged_import
from app.services.voter_imports.constants import (
    SELF_APPROVE_MESSAGE,
    STATUS_APPROVED,
    STATUS_PENDING,
    TYPE_FULL,
    TYPE_PARTIAL,
    hash_voter_id_for_import,
)
from app.services.voter_imports.util import decode_json, loads_json


def filename_for_viewer(batch: VoterImportBatch, *, is_reviewer: bool) -> str:
    """Redact original filename for non-reviewers on pending/approved batches."""
    name = batch.filename or "upload"
    if is_reviewer:
        return name
    if batch.status in {STATUS_PENDING, STATUS_APPROVED}:
        hashed = hash_voter_id_for_import(name) or "h:unknown"
        return f"upload-{hashed[2:10] if hashed.startswith('h:') else 'file'}"
    return name


def approval_required(import_type: str, settings: Settings | None = None) -> bool:
    cfg = settings or load_settings()
    if import_type == TYPE_FULL:
        return bool(cfg.import_approval_full)
    if import_type == TYPE_PARTIAL:
        return bool(cfg.import_approval_partial)
    raise ServiceError("Unknown import type", 400, "import_type")


def selected_fields_list(batch: VoterImportBatch) -> list[str] | None:
    if not batch.selected_fields_json:
        return None
    # selected_fields_json is a JSON array (encode() of a list); use shared loads_json.
    data = loads_json(batch.selected_fields_json)
    if not isinstance(data, list):
        return None
    return [str(item) for item in data]


def ensure_can_upload(user: User) -> None:
    if not can_upload_staged_import(user):
        raise ServiceError("Not allowed to upload imports", 403)


def ensure_can_view(batch: VoterImportBatch, user: User) -> None:
    if can_review_imports(user):
        return
    if batch.submitted_by == user.id:
        return
    # 404 (not 403) so existence of others' batches is not an oracle.
    raise ServiceError("Import batch not found", 404)


def ensure_can_review(user: User, batch: VoterImportBatch) -> None:
    if not can_review_imports(user):
        raise ServiceError("Manager or Super Admin role required", 403)
    if batch.submitted_by == user.id:
        raise ServiceError(SELF_APPROVE_MESSAGE, 403)


def get_batch(db: Session, batch_id: int) -> VoterImportBatch:
    row = db.get(VoterImportBatch, batch_id)
    if row is None:
        raise ServiceError("Import batch not found", 404)
    return row


def list_batches(
    db: Session,
    user: User,
    *,
    status: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[VoterImportBatch], int]:
    page_size = min(max(1, page_size), 100)
    page = max(1, page)
    filters = []
    if not can_review_imports(user):
        filters.append(VoterImportBatch.submitted_by == user.id)
    if status:
        filters.append(VoterImportBatch.status == status)
    count_stmt = select(func.count()).select_from(VoterImportBatch)
    if filters:
        count_stmt = count_stmt.where(*filters)
    total = int(db.scalar(count_stmt) or 0)
    stmt = select(VoterImportBatch)
    if filters:
        stmt = stmt.where(*filters)
    rows = list(
        db.scalars(
            stmt.order_by(VoterImportBatch.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    return rows, total


def batch_summary(batch: VoterImportBatch, *, is_reviewer: bool = True) -> dict[str, Any]:
    return {
        "id": batch.id,
        "import_type": batch.import_type,
        "filename": filename_for_viewer(batch, is_reviewer=is_reviewer),
        "status": batch.status,
        "submitted_by": batch.submitted_by,
        "submitted_at": batch.submitted_at,
        "reviewed_by": batch.reviewed_by,
        "reviewed_at": batch.reviewed_at,
        "review_note": batch.review_note,
        "committed_at": batch.committed_at,
        "committed_by": batch.committed_by,
        "rolled_back_at": batch.rolled_back_at,
        "rolled_back_by": batch.rolled_back_by,
        "clear_blanks": batch.clear_blanks,
        "selected_fields": selected_fields_list(batch),
        "mark_missing_inactive": batch.mark_missing_inactive,
        "restore_deleted": getattr(batch, "restore_deleted", False),
        "scope": decode_json(batch.scope_json) if batch.scope_json else {},
        "scope_confirmed": batch.scope_confirmed,
        "total_rows": batch.total_rows,
        "count_new": batch.count_new,
        "count_matched_changed": batch.count_matched_changed,
        "count_matched_unchanged": batch.count_matched_unchanged,
        "count_duplicate": batch.count_duplicate,
        "count_invalid": batch.count_invalid,
        "count_missing": batch.count_missing,
        "count_conflict": batch.count_conflict,
        "count_deleted_existing": getattr(batch, "count_deleted_existing", 0),
        "rollback_skipped_json": getattr(batch, "rollback_skipped_json", None),
    }
