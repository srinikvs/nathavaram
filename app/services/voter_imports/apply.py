"""Commit / apply staged import rows to production voters.

Revisions are reserved with ``allocate_revisions_for_apply`` in the **same transaction**
as the voter writes. ``pull_changes`` also caps ``server_revision`` at
``max(Voter.revision)`` so a client cursor cannot skip updates.

Mark-missing daily ledger is charged to the approver who enabled mark-missing
(``reviewed_by``), falling back to the committer on auto-commit. Unique on
``batch_id`` — retries do not double-charge. Rollback does **not** refund.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.constants import DATA_FIELDS
from app.errors import ServiceError
from app.models import ImportMissingInactiveLedger, User, Voter, VoterImportBatch, VoterImportRow
from app.permissions import is_admin
from app.services.voters import is_unrecoverable_soft_delete, normalize_voter_id
from app.services.voter_imports.constants import (
    APPLY_CLASSES,
    CLASS_DELETED_EXISTING,
    CLASS_MISSING,
    CLASS_NEW,
    DEFAULT_MISSING_INACTIVE_DAILY_CAP,
    NOT_APPROVED,
    REASON_ALREADY_EXISTS,
    REASON_ALREADY_EXISTS_DELETED,
    REASON_CHANGED_SINCE_STAGING,
    REASON_EXPECTED_SOFT_DELETED,
    REASON_HARD_DELETED,
    REASON_MISSING_INACTIVE_SKIPPED,
    REASON_MISSING_OR_INACTIVE,
    REASON_RESTORE_NOT_OPTED,
    REASON_UNRESTORABLE,
    REASON_VOTER_REQUIRED,
    ROW_APPROVED,
    ROW_CONFLICT,
    ROW_SKIPPED,
    SCRUBBED_COMMIT_MESSAGE,
    STATUS_APPROVED,
    STATUS_COMMITTED,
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
from app.services.voter_imports.writes import cas_update_voter, create_voter_from_payload
from app.validation import dump_dt


def _planned_missing_inactive(rows: list[VoterImportRow], batch: VoterImportBatch) -> int:
    if not batch.mark_missing_inactive:
        return 0
    return sum(
        1
        for row in rows
        if row.row_decision == ROW_APPROVED and row.classification == CLASS_MISSING and row.voter_id
    )


def reserve_missing_daily_cap(
    db: Session,
    batch: VoterImportBatch,
    actor: User,
    planned: int,
) -> ImportMissingInactiveLedger | None:
    """Reserve against the Manager 24h mark-missing ledger (actual count later).

    Charged to the approver (``batch.reviewed_by``), falling back to the committer.
    Unique on ``batch_id``: retries must not double-charge. Rollback does not refund.
    """
    if planned <= 0:
        return None
    existing = db.scalar(
        select(ImportMissingInactiveLedger).where(
            ImportMissingInactiveLedger.batch_id == batch.id
        )
    )
    if existing is not None:
        return existing

    charge_user_id = batch.reviewed_by or actor.id
    charge_user = db.get(User, charge_user_id) or actor
    locked = db.execute(
        select(User).where(User.id == charge_user.id).with_for_update()
    ).scalar_one()
    assert locked.id == charge_user.id
    from app.services.voter_imports.commit import load_settings

    settings = load_settings()
    daily_cap = int(
        getattr(settings, "import_missing_inactive_daily_cap", DEFAULT_MISSING_INACTIVE_DAILY_CAP)
        or 0
    )
    stamp = now()
    # Cap is checked against the charged approver; Super Admin committers may exceed it.
    if daily_cap > 0 and not is_admin(charge_user) and not is_admin(actor):
        cutoff = dump_dt(datetime.now(timezone.utc) - timedelta(hours=24))
        prior = int(
            db.scalar(
                select(func.coalesce(func.sum(ImportMissingInactiveLedger.count), 0)).where(
                    ImportMissingInactiveLedger.user_id == charge_user.id,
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
    row = ImportMissingInactiveLedger(
        user_id=charge_user.id,
        batch_id=batch.id,
        count=planned,
        created_at=stamp,
    )
    db.add(row)
    db.flush()
    return row


def count_commit_revisions(rows: list[VoterImportRow], batch: VoterImportBatch) -> int:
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


def _apply_missing_row(
    db: Session,
    batch: VoterImportBatch,
    row: VoterImportRow,
    by_id: dict[str, Voter],
    rev_iter: Iterator[int],
) -> tuple[int, int]:
    """Returns (conflicts_delta, marked_inactive_delta)."""
    if not batch.mark_missing_inactive or not row.voter_id:
        row.row_decision = ROW_SKIPPED
        return 0, 0
    if not (batch.scope_confirmed and batch.scope_json):
        row.row_decision = ROW_SKIPPED
        row.invalid_reason = REASON_MISSING_INACTIVE_SKIPPED
        return 0, 0
    voter = by_id.get(row.voter_id)
    if voter is None or voter.deleted_at is not None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_MISSING_OR_INACTIVE
        return 1, 0
    if row.before_revision is not None and voter.revision != row.before_revision:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_CHANGED_SINCE_STAGING
        return 1, 0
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
        return 1, 0
    voter.deleted_at = stamp
    voter.revision = new_rev
    voter.updated_at = stamp
    voter.source_id = batch.source_id
    row.applied_revision = new_rev
    return 0, 1


def _apply_new_row(
    db: Session,
    batch: VoterImportBatch,
    row: VoterImportRow,
    payload: dict[str, Any],
    by_id: dict[str, Voter],
    rev_iter: Iterator[int],
) -> int:
    voter_id = normalize_voter_id(row.voter_id or payload.get("voter_id") or "")
    existing = by_id.get(voter_id) or db.get(Voter, voter_id)
    if existing is not None and existing.deleted_at is None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_ALREADY_EXISTS
        return 1
    if existing is not None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_ALREADY_EXISTS_DELETED
        return 1
    voter = create_voter_from_payload(
        db,
        voter_id=voter_id,
        payload=payload,
        source_id=batch.source_id,
        revision=next(rev_iter),
    )
    row.applied_revision = voter.revision
    by_id[voter_id] = voter
    return 0


def _apply_restore_row(
    db: Session,
    batch: VoterImportBatch,
    row: VoterImportRow,
    payload: dict[str, Any],
    by_id: dict[str, Voter],
    rev_iter: Iterator[int],
) -> int:
    if not batch.restore_deleted:
        row.row_decision = ROW_SKIPPED
        row.invalid_reason = REASON_RESTORE_NOT_OPTED
        return 0
    if not row.voter_id:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_VOTER_REQUIRED
        return 1
    voter = by_id.get(row.voter_id)
    if voter is None or voter.deleted_at is None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_EXPECTED_SOFT_DELETED
        return 1
    if voter.hard_deleted_at is not None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_HARD_DELETED
        return 1
    if is_unrecoverable_soft_delete(voter):
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_UNRESTORABLE
        return 1
    clean = {k: v for k, v in payload.items() if not k.startswith("_")}
    live_before = {f: getattr(voter, f) for f in DATA_FIELDS if f != "voter_id"}
    live_before["deleted_at"] = voter.deleted_at
    changed_keys = [k for k in clean if k in DATA_FIELDS and k != "voter_id"]
    snap = {k: live_before.get(k) for k in changed_keys}
    snap["deleted_at"] = voter.deleted_at
    row.before_json = encode(snap)
    new_rev = cas_update_voter(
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
        return 1
    row.applied_revision = new_rev
    return 0


def _apply_matched_row(
    db: Session,
    batch: VoterImportBatch,
    row: VoterImportRow,
    payload: dict[str, Any],
    by_id: dict[str, Voter],
    rev_iter: Iterator[int],
) -> int:
    if not row.voter_id:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_VOTER_REQUIRED
        return 1
    voter = by_id.get(row.voter_id)
    if voter is None or voter.deleted_at is not None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_MISSING_OR_INACTIVE
        return 1
    if not payload:
        row.row_decision = ROW_SKIPPED
        return 0
    new_rev = cas_update_voter(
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
        return 1
    row.applied_revision = new_rev
    return 0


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
    rev_pool = revisions if revisions is not None else allocate_revisions_short(
        db, count_commit_revisions(rows, batch)
    )
    rev_iter = iter(rev_pool)
    conflicts = 0
    planned_missing = _planned_missing_inactive(rows, batch)
    ledger = reserve_missing_daily_cap(db, batch, actor, planned_missing)
    marked_inactive = 0

    for row in rows:
        if row.row_decision != ROW_APPROVED:
            continue
        if row.classification not in APPLY_CLASSES.union({CLASS_MISSING}):
            continue
        if row.classification == CLASS_MISSING:
            c, m = _apply_missing_row(db, batch, row, by_id, rev_iter)
            conflicts += c
            marked_inactive += m
            continue
        payload = decode_json(row.payload_json)
        if row.classification == CLASS_NEW:
            conflicts += _apply_new_row(db, batch, row, payload, by_id, rev_iter)
        elif row.classification == CLASS_DELETED_EXISTING:
            conflicts += _apply_restore_row(db, batch, row, payload, by_id, rev_iter)
        else:
            conflicts += _apply_matched_row(db, batch, row, payload, by_id, rev_iter)

    if ledger is not None:
        ledger.count = marked_inactive
    batch.count_conflict = conflicts
    return conflicts


def commit_batch(db: Session, batch_id: int, user: User) -> VoterImportBatch:
    """Apply an approved batch. On apply failure the batch stays ``approved`` (retryable)."""
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    if is_scrubbed_batch(db, batch):
        raise ServiceError(SCRUBBED_COMMIT_MESSAGE, 409, "scrubbed")
    rows = list(
        db.scalars(select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)).all()
    )
    needed = count_commit_revisions(rows, batch)
    stamp = now()
    from app.services.voter_imports.decisions import transition_batch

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
        rev_pool = allocate_revisions_short(db, needed)
        apply_commit_rows(db, batch, actor=user, revisions=rev_pool)
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(batch)
    audit("commit", user, batch, conflicts=batch.count_conflict)
    return batch


# Back-compat aliases for patches / stage_import.
_count_commit_revisions = count_commit_revisions
_reserve_missing_daily_cap = reserve_missing_daily_cap
_cas_update_voter = cas_update_voter
_create_voter_from_payload = create_voter_from_payload
