"""Approve, reject, commit, rollback for staged imports.

Revision allocation vs apply
----------------------------
``allocate_revisions_short`` bumps ``sync_state`` in its own short transaction so the
FOR UPDATE lock is not held across the apply loop. Unused reserved revisions are
acceptable on failure.

Recovery when apply fails
-------------------------
* ``commit_batch``: APPROVED→COMMITTED and apply share one transaction. On failure the
  session rolls back, so the batch stays ``approved`` and a later ``commit_batch`` retry
  is safe (revisions may have been burned by the prior allocate).
* Auto-commit in ``stage_import``: on apply failure the batch is transitioned back to
  ``pending`` via ``transition_batch`` (see stage.py). A batch stuck in ``approved``
  after a crashed auto-commit path is returned to ``pending`` the same way on the next
  recovery attempt.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import load_settings
from app.constants import DATA_FIELDS
from app.errors import ServiceError
from app.models import ImportMissingInactiveLedger, User, Voter, VoterImportBatch, VoterImportRow
from app.permissions import can_rollback_import, is_admin
from app.services.retention import hash_voter_id_for_retention, retention_hmac_key
from app.services.revision import allocate_revision
from app.services.voters import is_unrecoverable_soft_delete, normalize_voter_id, soft_delete_voter
from app.services.voter_imports.constants import (
    APPLY_CLASSES,
    CLASS_DELETED_EXISTING,
    CLASS_DUPLICATE,
    CLASS_INVALID,
    CLASS_MATCHED_CHANGED,
    CLASS_MISSING,
    CLASS_NEW,
    NOT_APPROVED,
    NOT_COMMITTED,
    NOT_PENDING,
    REASON_ALREADY_ACTIVE,
    REASON_ALREADY_EXISTS,
    REASON_ALREADY_EXISTS_DELETED,
    REASON_CHANGED_SINCE_STAGING,
    REASON_EDITED_AFTER_COMMIT,
    REASON_EXPECTED_SOFT_DELETED,
    REASON_MISSING_INACTIVE_SKIPPED,
    REASON_MISSING_OR_INACTIVE,
    REASON_RESTORE_NOT_OPTED,
    REASON_REVISION_RACE,
    REASON_SOFT_DELETE_RACE,
    REASON_UNRESTORABLE,
    REASON_VOTER_GONE,
    REASON_VOTER_REQUIRED,
    REVIEW_NOTE_MAX,
    ROW_APPROVED,
    ROW_CONFLICT,
    ROW_REJECTED,
    ROW_SKIPPED,
    SCRUBBED_COMMIT_MESSAGE,
    SCRUBBED_ROLLBACK_MESSAGE,
    STATUS_APPROVED,
    STATUS_COMMITTED,
    STATUS_PARTIALLY_ROLLED_BACK,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_ROLLED_BACK,
)
from app.services.voter_imports.queries import ensure_can_review, get_batch
from app.services.voter_imports.util import (
    allocate_revisions_short,
    audit,
    decode_json,
    encode,
    is_scrubbed_batch,
    load_voters_by_ids,
    now,
)
from app.validation import dump_dt


def _retention_salt() -> str:
    settings = load_settings()
    return retention_hmac_key(
        secret_key=settings.secret_key,
        retention_hash_key=getattr(settings, "retention_hash_key", None),
    )


def _skip_entry(
    voter_id: str | None,
    reason: str,
    *,
    row_id: int | None = None,
    hash_salt: str | None = None,
) -> dict[str, Any]:
    """Rollback-skipped record: hashed voter_id + reason code only (no EPIC prefix)."""
    hashed: str | None = None
    if voter_id:
        text = str(voter_id)
        if text.startswith("h:"):
            hashed = text
        else:
            salt = hash_salt or _retention_salt()
            hashed = hash_voter_id_for_retention(text, salt)
    entry: dict[str, Any] = {
        "voter_id": hashed,
        "reason": reason,
    }
    if row_id is not None:
        entry["row_id"] = row_id
    return entry


def _planned_missing_inactive(rows: list[VoterImportRow], batch: VoterImportBatch) -> int:
    if not batch.mark_missing_inactive:
        return 0
    return sum(
        1
        for row in rows
        if row.row_decision == ROW_APPROVED and row.classification == CLASS_MISSING and row.voter_id
    )


def _reserve_missing_daily_cap(
    db: Session,
    batch: VoterImportBatch,
    actor: User,
    planned: int,
) -> ImportMissingInactiveLedger | None:
    """Atomically reserve against the Manager 24h mark-missing ledger (actual count later).

    Serializes on the actor's ``User`` row (SELECT FOR UPDATE), then inserts a ledger
    row for this batch. Super Admin is exempt from the cap but still gets a ledger row.
    """
    if planned <= 0:
        return None
    # Serialize concurrent commits for this manager.
    locked = db.execute(select(User).where(User.id == actor.id).with_for_update()).scalar_one()
    assert locked.id == actor.id
    settings = load_settings()
    daily_cap = int(getattr(settings, "import_missing_inactive_daily_cap", 1000) or 0)
    stamp = now()
    if daily_cap > 0 and not is_admin(actor):
        cutoff = dump_dt(datetime.now(timezone.utc) - timedelta(hours=24))
        prior = int(
            db.scalar(
                select(func.coalesce(func.sum(ImportMissingInactiveLedger.count), 0)).where(
                    ImportMissingInactiveLedger.user_id == actor.id,
                    ImportMissingInactiveLedger.created_at >= cutoff,
                )
            )
            or 0
        )
        if prior + planned > daily_cap:
            raise ServiceError(
                f"Marking missing inactive would exceed your 24-hour cap "
                f"({daily_cap}; already used {prior}). Super Admin only above the cap.",
                403,
                "mark_missing_inactive",
            )
    existing = db.scalar(
        select(ImportMissingInactiveLedger).where(
            ImportMissingInactiveLedger.batch_id == batch.id
        )
    )
    if existing is not None:
        existing.count = planned
        existing.created_at = stamp
        existing.user_id = actor.id
        db.flush()
        return existing
    row = ImportMissingInactiveLedger(
        user_id=actor.id,
        batch_id=batch.id,
        count=planned,
        created_at=stamp,
    )
    db.add(row)
    db.flush()
    return row


def _auto_approve_rows(db: Session, batch: VoterImportBatch) -> None:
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
    # Atomic: only update the row while its batch is still pending.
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
        # Distinguish not-found vs status race.
        row = db.get(VoterImportRow, row_id)
        if row is None or row.batch_id != batch_id:
            raise ServiceError("Import row not found", 404)
        if row.classification in {CLASS_INVALID, CLASS_DUPLICATE}:
            raise ServiceError("Invalid or duplicate rows cannot be approved", 400, "row_decision")
        raise ServiceError(NOT_PENDING, 409, "status")
    db.commit()
    row = db.get(VoterImportRow, row_id)
    assert row is not None
    audit("row_decision", user, batch, row_id=row.id, decision=decision)
    return row


def approve_batch(
    db: Session,
    batch_id: int,
    user: User,
    *,
    review_note: str = "",
    mark_missing_inactive: bool = False,
    restore_deleted: bool = False,
    missing_confirm_count: int | None = None,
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
    if mark_missing_inactive:
        if not (batch.scope_confirmed and batch.scope_json):
            raise ServiceError(
                "Confirm an explicit import scope before marking missing voters inactive",
                400,
                "mark_missing_inactive",
            )
        if missing_confirm_count is None or missing_confirm_count != batch.count_missing:
            raise ServiceError(
                f"Type the missing count ({batch.count_missing}) to confirm mark-inactive",
                400,
                "missing_confirm_count",
            )
        settings = load_settings()
        # Per-approve cap = min(configured, max(1, ceil(10% of valid scoped rows))).
        # Valid scoped = live voters represented by this batch (excludes invalid/duplicate).
        # Configured 0 => Super Admin only.
        configured = int(getattr(settings, "import_missing_inactive_cap", 500))
        if configured < 0:
            configured = 0
        if configured == 0:
            if not is_admin(user):
                raise ServiceError(
                    "Marking missing voters inactive is Super Admin only when the safety cap is 0",
                    403,
                    "mark_missing_inactive",
                )
        else:
            scope_size = max(
                (batch.count_new or 0)
                + (batch.count_matched_changed or 0)
                + (batch.count_matched_unchanged or 0)
                + (batch.count_deleted_existing or 0)
                + (batch.count_missing or 0),
                1,
            )
            percent_cap = max(1, math.ceil(scope_size * 0.1))
            cap = min(configured, percent_cap)
            if batch.count_missing > cap and not is_admin(user):
                raise ServiceError(
                    f"Marking {batch.count_missing} missing voters inactive exceeds the safety "
                    f"cap ({cap}); Super Admin only",
                    403,
                    "mark_missing_inactive",
                )
        # Daily rolling cap is enforced atomically at commit (ledger of rows actually
        # marked inactive), not here against staged count_missing.

    stamp = now()
    batch = transition_batch(
        db,
        batch_id,
        from_status=STATUS_PENDING,
        values={
            "status": STATUS_APPROVED,
            "reviewed_by": user.id,
            "reviewed_at": stamp,
            "review_note": note or None,
            "mark_missing_inactive": bool(mark_missing_inactive),
            "restore_deleted": bool(restore_deleted),
        },
        conflict_message=NOT_PENDING,
    )
    _auto_approve_rows(db, batch)
    db.commit()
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
    batch = transition_batch(
        db,
        batch_id,
        from_status=STATUS_PENDING,
        values={
            "status": STATUS_REJECTED,
            "reviewed_by": user.id,
            "reviewed_at": stamp,
            "review_note": note,
        },
        conflict_message=NOT_PENDING,
    )
    db.commit()
    db.refresh(batch)
    audit("reject", user, batch)
    return batch


def _cas_update_voter(
    db: Session,
    voter: Voter,
    *,
    expected_revision: int | None,
    payload: dict[str, Any],
    source_id: str | None,
    clear_deleted: bool = False,
    new_revision: int | None = None,
) -> int | None:
    """Apply field updates only if revision still matches. Returns new revision or None."""
    values: dict[str, Any] = {
        "updated_at": now(),
        "source_id": source_id,
    }
    for field, value in payload.items():
        if field.startswith("_") or field == "voter_id" or field not in DATA_FIELDS:
            continue
        values[field] = value
    if clear_deleted:
        values["deleted_at"] = None
        values["hard_deleted_at"] = None
    new_rev = new_revision if new_revision is not None else allocate_revision(db)
    values["revision"] = new_rev
    stmt = update(Voter).where(Voter.voter_id == voter.voter_id)
    if expected_revision is not None:
        stmt = stmt.where(Voter.revision == expected_revision)
    result = db.execute(stmt.values(**values))
    if result.rowcount != 1:
        return None
    for key, value in values.items():
        setattr(voter, key, value)
    return new_rev


def _create_voter_from_payload(
    db: Session,
    *,
    voter_id: str,
    payload: dict[str, Any],
    source_id: str | None,
    revision: int | None = None,
) -> Voter:
    stamp = now()
    voter = Voter(voter_id=voter_id, revision=0)
    db.add(voter)
    voter.created_at = stamp
    voter.updated_at = stamp
    voter.source_id = source_id
    voter.deleted_at = None
    voter.hard_deleted_at = None
    for field in DATA_FIELDS:
        setattr(voter, field, payload.get(field))
    voter.revision = revision if revision is not None else allocate_revision(db)
    return voter


def _count_commit_revisions(rows: list[VoterImportRow], batch: VoterImportBatch) -> int:
    n = 0
    for row in rows:
        if row.row_decision != ROW_APPROVED:
            continue
        if row.classification == CLASS_MISSING and batch.mark_missing_inactive:
            n += 1
        elif row.classification in APPLY_CLASSES:
            if row.classification == CLASS_DELETED_EXISTING and not batch.restore_deleted:
                continue
            n += 1
    return n


def apply_commit_rows(
    db: Session,
    batch: VoterImportBatch,
    *,
    actor: User,
    revisions: list[int] | None = None,
) -> int:
    rows = list(
        db.scalars(select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)).all()
    )
    voter_ids = [r.voter_id for r in rows if r.voter_id]
    by_id = load_voters_by_ids(db, voter_ids)
    # Revisions are reserved in a short separate transaction (see commit_batch / stage)
    # so sync_state FOR UPDATE is not held across the whole apply loop.
    rev_pool = revisions if revisions is not None else allocate_revisions_short(
        db, _count_commit_revisions(rows, batch)
    )
    rev_iter = iter(rev_pool)
    conflicts = 0
    planned_missing = _planned_missing_inactive(rows, batch)
    ledger = _reserve_missing_daily_cap(db, batch, actor, planned_missing)
    marked_inactive = 0

    for row in rows:
        if row.row_decision != ROW_APPROVED:
            continue
        if row.classification not in APPLY_CLASSES.union({CLASS_MISSING}):
            continue

        if row.classification == CLASS_MISSING:
            if not batch.mark_missing_inactive or not row.voter_id:
                row.row_decision = ROW_SKIPPED
                continue
            if not (batch.scope_confirmed and batch.scope_json):
                row.row_decision = ROW_SKIPPED
                row.invalid_reason = REASON_MISSING_INACTIVE_SKIPPED
                continue
            voter = by_id.get(row.voter_id)
            if voter is None or voter.deleted_at is not None:
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = REASON_MISSING_OR_INACTIVE
                conflicts += 1
                continue
            if row.before_revision is not None and voter.revision != row.before_revision:
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = REASON_CHANGED_SINCE_STAGING
                conflicts += 1
                continue
            expected = voter.revision
            stamp = now()
            new_rev = next(rev_iter)
            result = db.execute(
                update(Voter)
                .where(Voter.voter_id == voter.voter_id, Voter.revision == expected)
                .values(
                    deleted_at=stamp,
                    revision=new_rev,
                    updated_at=stamp,
                    source_id=batch.source_id,
                )
            )
            if result.rowcount != 1:
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = REASON_CHANGED_SINCE_STAGING
                conflicts += 1
                continue
            voter.deleted_at = stamp
            voter.revision = new_rev
            voter.updated_at = stamp
            voter.source_id = batch.source_id
            row.applied_revision = new_rev
            marked_inactive += 1
            continue

        payload = decode_json(row.payload_json)
        if row.classification == CLASS_NEW:
            voter_id = normalize_voter_id(row.voter_id or payload.get("voter_id") or "")
            existing = by_id.get(voter_id) or db.get(Voter, voter_id)
            if existing is not None and existing.deleted_at is None:
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = REASON_ALREADY_EXISTS
                conflicts += 1
                continue
            if existing is not None:
                # Soft/hard deleted should never reach NEW after classification, but guard.
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = REASON_ALREADY_EXISTS_DELETED
                conflicts += 1
                continue
            voter = _create_voter_from_payload(
                db,
                voter_id=voter_id,
                payload=payload,
                source_id=batch.source_id,
                revision=next(rev_iter),
            )
            row.applied_revision = voter.revision
            by_id[voter_id] = voter
            continue

        if row.classification == CLASS_DELETED_EXISTING:
            if not batch.restore_deleted:
                row.row_decision = ROW_SKIPPED
                row.invalid_reason = REASON_RESTORE_NOT_OPTED
                continue
            if not row.voter_id:
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = REASON_VOTER_REQUIRED
                conflicts += 1
                continue
            voter = by_id.get(row.voter_id)
            if voter is None or voter.deleted_at is None:
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = REASON_EXPECTED_SOFT_DELETED
                conflicts += 1
                continue
            if is_unrecoverable_soft_delete(voter):
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = REASON_UNRESTORABLE
                conflicts += 1
                continue
            clean = {k: v for k, v in payload.items() if not k.startswith("_")}
            # Capture live field values now for rollback (staging kept minimal before_json).
            live_before = {f: getattr(voter, f) for f in DATA_FIELDS if f != "voter_id"}
            live_before["deleted_at"] = voter.deleted_at
            changed_keys = [k for k in clean if k in DATA_FIELDS and k != "voter_id"]
            snap = {k: live_before.get(k) for k in changed_keys}
            snap["deleted_at"] = voter.deleted_at
            row.before_json = encode(snap)
            new_rev = _cas_update_voter(
                db,
                voter,
                expected_revision=row.before_revision,
                payload=clean,
                source_id=batch.source_id,
                clear_deleted=True,
                new_revision=next(rev_iter),
            )
            if new_rev is None:
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = REASON_CHANGED_SINCE_STAGING
                conflicts += 1
                continue
            row.applied_revision = new_rev
            continue

        # matched_changed
        if not row.voter_id:
            row.row_decision = ROW_CONFLICT
            row.invalid_reason = REASON_VOTER_REQUIRED
            conflicts += 1
            continue
        voter = by_id.get(row.voter_id)
        if voter is None or voter.deleted_at is not None:
            row.row_decision = ROW_CONFLICT
            row.invalid_reason = REASON_MISSING_OR_INACTIVE
            conflicts += 1
            continue
        if not payload:
            row.row_decision = ROW_SKIPPED
            continue
        new_rev = _cas_update_voter(
            db,
            voter,
            expected_revision=row.before_revision,
            payload=payload,
            source_id=batch.source_id,
            new_revision=next(rev_iter),
        )
        if new_rev is None:
            row.row_decision = ROW_CONFLICT
            row.invalid_reason = REASON_CHANGED_SINCE_STAGING
            conflicts += 1
            continue
        row.applied_revision = new_rev

    if ledger is not None:
        # Authoritative count = rows actually soft-deactivated this commit.
        ledger.count = marked_inactive
    batch.count_conflict = conflicts
    return conflicts


def commit_batch(db: Session, batch_id: int, user: User) -> VoterImportBatch:
    """Apply an approved batch. On apply failure the batch stays ``approved`` (retryable).

    See module docstring for revision-allocation recovery notes.
    """
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    if is_scrubbed_batch(db, batch):
        raise ServiceError(SCRUBBED_COMMIT_MESSAGE, 409, "scrubbed")
    # Recovery: approved batch left after a failed apply is retried here as usual.
    rows = list(
        db.scalars(select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)).all()
    )
    needed = _count_commit_revisions(rows, batch)
    # Short txn: bump sync_state and release the lock before the apply loop.
    rev_pool = allocate_revisions_short(db, needed)
    batch = get_batch(db, batch_id)
    stamp = now()
    batch = transition_batch(
        db,
        batch_id,
        from_status=STATUS_APPROVED,
        values={
            "status": STATUS_COMMITTED,
            "committed_at": stamp,
            "committed_by": user.id,
        },
        conflict_message=NOT_APPROVED,
    )
    try:
        apply_commit_rows(db, batch, actor=user, revisions=rev_pool)
        db.commit()
    except Exception:
        # Roll back APPROVED→COMMITTED; batch remains approved for a later retry.
        db.rollback()
        raise
    db.refresh(batch)
    audit("commit", user, batch, conflicts=batch.count_conflict)
    return batch


def rollback_batch(
    db: Session, batch_id: int, user: User, *, review_note: str = ""
) -> VoterImportBatch:
    if not can_rollback_import(user):
        raise ServiceError("Super Admin role required to roll back imports", 403)
    note = (review_note or "").strip()
    if len(note) > REVIEW_NOTE_MAX:
        raise ServiceError(
            f"Review note must be at most {REVIEW_NOTE_MAX} characters",
            400,
            "review_note",
        )
    prior = get_batch(db, batch_id)
    if is_scrubbed_batch(db, prior):
        raise ServiceError(SCRUBBED_ROLLBACK_MESSAGE, 409, "scrubbed")
    if prior.status not in {STATUS_COMMITTED, STATUS_PARTIALLY_ROLLED_BACK}:
        # Allow retry? Only committed. Partial is already done.
        if prior.status == STATUS_PARTIALLY_ROLLED_BACK:
            raise ServiceError("Import was already partially rolled back", 409, "status")
        raise ServiceError(NOT_COMMITTED, 409, "status")

    stamp = now()
    prior_note = prior.review_note or ""
    new_note = (
        f"{prior_note}\nRollback: {note}".strip()
        if note and prior_note
        else (f"Rollback: {note}" if note else prior_note or None)
    )
    batch = transition_batch(
        db,
        batch_id,
        from_status=STATUS_COMMITTED,
        values={
            "status": STATUS_ROLLED_BACK,  # may downgrade to partial below
            "rolled_back_at": stamp,
            "rolled_back_by": user.id,
            "review_note": new_note,
        },
        conflict_message=NOT_COMMITTED,
    )

    rows = list(
        db.scalars(
            select(VoterImportRow).where(
                VoterImportRow.batch_id == batch.id,
                VoterImportRow.row_decision == ROW_APPROVED,
                VoterImportRow.applied_revision.is_not(None),
            )
        ).all()
    )
    voter_ids = [r.voter_id for r in rows if r.voter_id]
    by_id = load_voters_by_ids(db, voter_ids)
    skipped: list[dict[str, Any]] = []
    try:
        for row in rows:
            if not row.voter_id or row.applied_revision is None:
                continue
            voter = by_id.get(row.voter_id)
            if voter is None:
                skipped.append(_skip_entry(row.voter_id, REASON_VOTER_GONE, row_id=row.id))
                continue
            if voter.revision != row.applied_revision:
                skipped.append(
                    _skip_entry(row.voter_id, REASON_EDITED_AFTER_COMMIT, row_id=row.id)
                )
                row.invalid_reason = REASON_EDITED_AFTER_COMMIT
                continue

            if row.classification == CLASS_NEW:
                if voter.deleted_at is None:
                    ok = soft_delete_voter(
                        db,
                        voter,
                        batch.source_id or "import-rollback",
                        now(),
                        expected_revision=row.applied_revision,
                    )
                    if not ok:
                        skipped.append(
                            _skip_entry(
                                row.voter_id, REASON_EDITED_AFTER_COMMIT, row_id=row.id
                            )
                        )
                continue

            if row.classification == CLASS_DELETED_EXISTING:
                # Restore pre-restore field values, then re-soft-delete (both CAS).
                if voter.deleted_at is not None:
                    continue
                before = decode_json(row.before_json)
                restore = {
                    k: v
                    for k, v in before.items()
                    if k in DATA_FIELDS and k != "voter_id"
                }
                new_rev = _cas_update_voter(
                    db,
                    voter,
                    expected_revision=row.applied_revision,
                    payload=restore,
                    source_id=batch.source_id,
                )
                if new_rev is None:
                    skipped.append(
                        _skip_entry(
                            row.voter_id, REASON_EDITED_AFTER_COMMIT, row_id=row.id
                        )
                    )
                    continue
                ok = soft_delete_voter(
                    db,
                    voter,
                    batch.source_id or "import-rollback",
                    now(),
                    expected_revision=new_rev,
                )
                if not ok:
                    skipped.append(
                        _skip_entry(
                            row.voter_id, REASON_SOFT_DELETE_RACE, row_id=row.id
                        )
                    )
                continue

            if row.classification == CLASS_MISSING:
                # Undelete if we soft-deleted on commit.
                if voter.deleted_at is None:
                    skipped.append(
                        _skip_entry(row.voter_id, REASON_ALREADY_ACTIVE, row_id=row.id)
                    )
                    continue
                new_rev = _cas_update_voter(
                    db,
                    voter,
                    expected_revision=row.applied_revision,
                    payload={},
                    source_id=batch.source_id,
                    clear_deleted=True,
                )
                if new_rev is None:
                    skipped.append(
                        _skip_entry(row.voter_id, REASON_REVISION_RACE, row_id=row.id)
                    )
                continue

            if row.classification == CLASS_MATCHED_CHANGED:
                before = decode_json(row.before_json)
                restore = {
                    k: v
                    for k, v in before.items()
                    if k in DATA_FIELDS and k != "voter_id"
                }
                new_rev = _cas_update_voter(
                    db,
                    voter,
                    expected_revision=row.applied_revision,
                    payload=restore,
                    source_id=batch.source_id,
                )
                if new_rev is None:
                    skipped.append(
                        _skip_entry(
                            row.voter_id, REASON_EDITED_AFTER_COMMIT, row_id=row.id
                        )
                    )

        if skipped:
            batch.status = STATUS_PARTIALLY_ROLLED_BACK
            batch.rollback_skipped_json = encode(skipped)
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(batch)
    audit("rollback", user, batch, skipped=len(skipped))
    return batch
