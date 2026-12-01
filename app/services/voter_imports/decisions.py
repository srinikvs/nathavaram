"""Approve, reject, and per-row decisions for staged imports."""

from __future__ import annotations

import math
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.errors import ServiceError
from app.models import User, VoterImportBatch, VoterImportRow
from app.permissions import is_admin
from app.services.voter_imports.constants import (
    APPLY_CLASSES,
    CLASS_DELETED_EXISTING,
    CLASS_DUPLICATE,
    CLASS_INVALID,
    CLASS_MISSING,
    DEFAULT_MISSING_INACTIVE_CAP,
    DEFAULT_SCOPE_MAX_VOTERS,
    MISSING_INACTIVE_PERCENT_CAP,
    NOT_PENDING,
    REVIEW_NOTE_MAX,
    ROW_APPROVED,
    ROW_REJECTED,
    STATUS_APPROVED,
    STATUS_PENDING,
    STATUS_REJECTED,
)
from app.services.voter_imports.queries import ensure_can_review, get_batch
from app.services.voter_imports.util import audit, decode_json, now


def auto_approve_rows(db: Session, batch: VoterImportBatch) -> None:
    for row in db.scalars(
        select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
    ).all():
        if row.row_decision is not None:
            continue
        if row.classification in APPLY_CLASSES or (
            row.classification == CLASS_MISSING and batch.mark_missing_inactive
        ):
            if row.classification == CLASS_DELETED_EXISTING and not batch.restore_deleted:
                continue
            row.row_decision = ROW_APPROVED
        elif row.classification in {CLASS_INVALID, CLASS_DUPLICATE}:
            row.row_decision = ROW_REJECTED


def transition_batch(
    db: Session,
    batch_id: int,
    *,
    from_status: str,
    values: dict[str, Any],
    conflict_message: str,
) -> VoterImportBatch:
    result = db.execute(
        update(VoterImportBatch)
        .where(VoterImportBatch.id == batch_id, VoterImportBatch.status == from_status)
        .values(**values)
    )
    if result.rowcount != 1:
        raise ServiceError(conflict_message, 409, "status")
    db.flush()
    return get_batch(db, batch_id)


def set_row_decision(
    db: Session, batch_id: int, row_id: int, user: User, decision: str
) -> VoterImportRow:
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    if decision not in {ROW_APPROVED, ROW_REJECTED}:
        raise ServiceError("row_decision must be approved or rejected", 400, "row_decision")
    row = db.get(VoterImportRow, row_id)
    if row is None or row.batch_id != batch_id:
        raise ServiceError("Import row not found", 404)
    if decision == ROW_APPROVED:
        if row.classification == CLASS_MISSING and not batch.mark_missing_inactive:
            raise ServiceError(
                "Cannot approve missing rows unless mark-missing-inactive is enabled on the batch",
                400,
                "row_decision",
            )
        if row.classification == CLASS_DELETED_EXISTING and not batch.restore_deleted:
            raise ServiceError(
                "Cannot approve deleted-existing rows unless restore-deleted is enabled on the batch",
                400,
                "row_decision",
            )
    result = db.execute(
        update(VoterImportRow)
        .where(
            VoterImportRow.id == row_id,
            VoterImportRow.batch_id == batch_id,
            VoterImportRow.classification.notin_([CLASS_INVALID, CLASS_DUPLICATE]),
        )
        .where(
            VoterImportRow.batch_id.in_(
                select(VoterImportBatch.id).where(
                    VoterImportBatch.id == batch_id,
                    VoterImportBatch.status == STATUS_PENDING,
                )
            )
        )
        .values(row_decision=decision)
    )
    if result.rowcount != 1:
        row = db.get(VoterImportRow, row_id)
        if row is None or row.batch_id != batch_id:
            raise ServiceError("Import row not found", 404)
        if row.classification in {CLASS_INVALID, CLASS_DUPLICATE}:
            raise ServiceError("Invalid or duplicate rows cannot be approved", 400, "row_decision")
        raise ServiceError(NOT_PENDING, 409, "status")
    db.commit()
    row = db.get(VoterImportRow, row_id)
    if row is None:
        raise ServiceError("Import row not found after decision", 500)
    audit("row_decision", user, batch, row_id=row.id, decision=decision)
    return row


def _expand_missing_on_confirm(
    db: Session, batch: VoterImportBatch
) -> None:
    """Compute missing rows when the approver confirms scope during review."""
    from app.services.voter_imports.stage import _add_missing_rows

    scope = decode_json(batch.scope_json) if batch.scope_json else {}
    if not scope:
        raise ServiceError(
            "No import scope available to confirm",
            400,
            "confirm_scope",
        )
    from app.services.voter_imports.commit import load_settings

    settings = load_settings()
    scope_max = int(
        getattr(settings, "import_scope_max_voters", DEFAULT_SCOPE_MAX_VOTERS)
        or DEFAULT_SCOPE_MAX_VOTERS
    )
    staging_rows: list[VoterImportRow] = []
    counts = {CLASS_MISSING: batch.count_missing or 0}
    # Include both raw and hashed forms so INVALID/DUPLICATE hashed EPICs still
    # count as "seen" when compared to live voter EPICs in _add_missing_rows.
    seen: dict[str, int] = {}
    for r in db.scalars(
        select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
    ).all():
        if not r.voter_id:
            continue
        seen[r.voter_id] = r.row_number
    _add_missing_rows(
        db,
        batch,
        scope={str(k): str(v) for k, v in scope.items()},
        seen_in_file=seen,
        staging_rows=staging_rows,
        counts=counts,
        scope_max_voters=max(1, scope_max),
    )
    if staging_rows:
        db.add_all(staging_rows)
    batch.scope_confirmed = True
    batch.count_missing = counts[CLASS_MISSING]
    db.flush()


def _validate_mark_missing(
    user: User,
    batch: VoterImportBatch,
    *,
    missing_confirm_count: int | None,
) -> None:
    if not (batch.scope_confirmed and batch.scope_json):
        raise ServiceError(
            "Confirm an explicit import scope before marking missing voters inactive",
            400,
            "mark_missing_inactive",
        )
    if missing_confirm_count is None or missing_confirm_count != batch.count_missing:
        raise ServiceError(
            "Type the missing count to confirm mark-inactive",
            400,
            "missing_confirm_count",
        )
    from app.services.voter_imports.commit import load_settings

    settings = load_settings()
    configured = int(
        getattr(settings, "import_missing_inactive_cap", DEFAULT_MISSING_INACTIVE_CAP)
    )
    if configured < 0:
        configured = 0
    if configured == 0:
        if not is_admin(user):
            raise ServiceError(
                "Marking missing voters inactive is Super Admin only when the safety cap is 0",
                403,
                "mark_missing_inactive",
            )
        return
    scope_size = max(
        (batch.count_new or 0)
        + (batch.count_matched_changed or 0)
        + (batch.count_matched_unchanged or 0)
        + (batch.count_deleted_existing or 0)
        + (batch.count_missing or 0),
        1,
    )
    percent_cap = max(1, math.ceil(scope_size * MISSING_INACTIVE_PERCENT_CAP))
    cap = min(configured, percent_cap)
    if batch.count_missing > cap and not is_admin(user):
        raise ServiceError(
            f"Marking {batch.count_missing} missing voters inactive exceeds the safety "
            f"cap ({cap}); Super Admin only",
            403,
            "mark_missing_inactive",
        )


def approve_batch(
    db: Session,
    batch_id: int,
    user: User,
    *,
    review_note: str = "",
    mark_missing_inactive: bool = False,
    restore_deleted: bool = False,
    missing_confirm_count: int | None = None,
    confirm_scope: bool = False,
) -> VoterImportBatch:
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    note = (review_note or "").strip()
    if len(note) > REVIEW_NOTE_MAX:
        raise ServiceError(
            f"Review note must be at most {REVIEW_NOTE_MAX} characters",
            400,
            "review_note",
        )
    stamp = now()
    need_scope = bool(confirm_scope and not batch.scope_confirmed)
    # CAS first so concurrent approvers cannot both expand/validate; expand + mark-missing
    # validation share this transaction and roll back with the claim on failure.
    try:
        batch = transition_batch(
            db,
            batch_id,
            from_status=STATUS_PENDING,
            values={
                "status": STATUS_APPROVED,
                "reviewed_by": user.id,
                "reviewed_at": stamp,
                "review_note": note or None,
                "mark_missing_inactive": False,
                "restore_deleted": bool(restore_deleted),
            },
            conflict_message=NOT_PENDING,
        )
        if need_scope:
            _expand_missing_on_confirm(db, batch)
        if mark_missing_inactive:
            _validate_mark_missing(
                user, batch, missing_confirm_count=missing_confirm_count
            )
            batch.mark_missing_inactive = True
        auto_approve_rows(db, batch)
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(batch)
    audit("approve", user, batch)
    return batch


def reject_batch(
    db: Session, batch_id: int, user: User, *, review_note: str
) -> VoterImportBatch:
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    note = (review_note or "").strip()
    if not note:
        raise ServiceError("A rejection reason is required", 400, "review_note")
    if len(note) > REVIEW_NOTE_MAX:
        raise ServiceError(
            f"Rejection reason must be at most {REVIEW_NOTE_MAX} characters",
            400,
            "review_note",
        )
    stamp = now()
    # Redact original filename for non-reviewer history (store hashed suffix only).
    from app.services.retention import scrub_import_batch_pii_immediate
    from app.services.voter_imports.constants import hash_voter_id_for_import

    hashed = hash_voter_id_for_import(batch.filename or "upload") or "h:unknown"
    redacted_name = f"rejected-{hashed[2:10] if hashed.startswith('h:') else 'file'}"
    try:
        batch = transition_batch(
            db,
            batch_id,
            from_status=STATUS_PENDING,
            values={
                "status": STATUS_REJECTED,
                "reviewed_by": user.id,
                "reviewed_at": stamp,
                "review_note": note,
                "filename": redacted_name[:255],
            },
            conflict_message=NOT_PENDING,
        )
        scrub_import_batch_pii_immediate(db, batch, keep_review_note=True)
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(batch)
    audit("reject", user, batch)
    return batch
