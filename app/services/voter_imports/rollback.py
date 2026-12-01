"""Admin-only rollback of a committed import batch.

Rollback does **not** refund the mark-missing daily ledger (safety limit, not a balance).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import load_settings
from app.constants import DATA_FIELDS
from app.errors import ServiceError
from app.models import User, Voter, VoterImportBatch, VoterImportRow
from app.permissions import can_rollback_import
from app.services.retention import hash_voter_id_for_retention, retention_hmac_key
from app.services.voters import soft_delete_voter
from app.services.voter_imports.constants import (
    CLASS_DELETED_EXISTING,
    CLASS_MATCHED_CHANGED,
    CLASS_MISSING,
    CLASS_NEW,
    NOT_COMMITTED,
    REASON_ALREADY_ACTIVE,
    REASON_EDITED_AFTER_COMMIT,
    REASON_REVISION_RACE,
    REASON_SOFT_DELETE_RACE,
    REASON_VOTER_GONE,
    REVIEW_NOTE_MAX,
    ROW_APPROVED,
    SCRUBBED_ROLLBACK_MESSAGE,
    STATUS_COMMITTED,
    STATUS_PARTIALLY_ROLLED_BACK,
    STATUS_ROLLED_BACK,
)
from app.services.voter_imports.decisions import transition_batch
from app.services.voter_imports.queries import get_batch
from app.services.voter_imports.util import (
    audit,
    decode_json,
    encode,
    is_scrubbed_batch,
    load_voters_by_ids,
    now,
)
from app.services.voter_imports.writes import cas_update_voter


def _retention_salt() -> str:
    settings = load_settings()
    return retention_hmac_key(
        secret_key=settings.secret_key,
        retention_hash_key=getattr(settings, "retention_hash_key", None),
    )


def skip_entry(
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


def _rollback_new(
    db: Session,
    batch: VoterImportBatch,
    row: VoterImportRow,
    voter: Voter,
    skipped: list[dict[str, Any]],
) -> None:
    if voter.deleted_at is not None:
        return
    ok = soft_delete_voter(
        db,
        voter,
        batch.source_id or "import-rollback",
        now(),
        expected_revision=row.applied_revision,
    )
    if not ok:
        skipped.append(skip_entry(row.voter_id, REASON_EDITED_AFTER_COMMIT, row_id=row.id))


def _rollback_restore(
    db: Session,
    batch: VoterImportBatch,
    row: VoterImportRow,
    voter: Voter,
    skipped: list[dict[str, Any]],
) -> None:
    if voter.deleted_at is not None:
        return
    before = decode_json(row.before_json)
    restore = {k: v for k, v in before.items() if k in DATA_FIELDS and k != "voter_id"}
    new_rev = cas_update_voter(
        db,
        voter,
        expected_revision=row.applied_revision,
        payload=restore,
        source_id=batch.source_id,
    )
    if new_rev is None:
        skipped.append(skip_entry(row.voter_id, REASON_EDITED_AFTER_COMMIT, row_id=row.id))
        return
    ok = soft_delete_voter(
        db,
        voter,
        batch.source_id or "import-rollback",
        now(),
        expected_revision=new_rev,
    )
    if not ok:
        skipped.append(skip_entry(row.voter_id, REASON_SOFT_DELETE_RACE, row_id=row.id))


def _rollback_missing(
    db: Session,
    batch: VoterImportBatch,
    row: VoterImportRow,
    voter: Voter,
    skipped: list[dict[str, Any]],
) -> None:
    if voter.deleted_at is None:
        skipped.append(skip_entry(row.voter_id, REASON_ALREADY_ACTIVE, row_id=row.id))
        return
    new_rev = cas_update_voter(
        db,
        voter,
        expected_revision=row.applied_revision,
        payload={},
        source_id=batch.source_id,
        clear_deleted=True,
    )
    if new_rev is None:
        skipped.append(skip_entry(row.voter_id, REASON_REVISION_RACE, row_id=row.id))


def _rollback_matched(
    db: Session,
    batch: VoterImportBatch,
    row: VoterImportRow,
    voter: Voter,
    skipped: list[dict[str, Any]],
) -> None:
    before = decode_json(row.before_json)
    restore = {k: v for k, v in before.items() if k in DATA_FIELDS and k != "voter_id"}
    new_rev = cas_update_voter(
        db,
        voter,
        expected_revision=row.applied_revision,
        payload=restore,
        source_id=batch.source_id,
    )
    if new_rev is None:
        skipped.append(skip_entry(row.voter_id, REASON_EDITED_AFTER_COMMIT, row_id=row.id))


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
            "status": STATUS_ROLLED_BACK,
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
    by_id = load_voters_by_ids(db, [r.voter_id for r in rows if r.voter_id])
    skipped: list[dict[str, Any]] = []
    try:
        for row in rows:
            if not row.voter_id or row.applied_revision is None:
                continue
            voter = by_id.get(row.voter_id)
            if voter is None:
                skipped.append(skip_entry(row.voter_id, REASON_VOTER_GONE, row_id=row.id))
                continue
            if voter.revision != row.applied_revision:
                skipped.append(
                    skip_entry(row.voter_id, REASON_EDITED_AFTER_COMMIT, row_id=row.id)
                )
                row.invalid_reason = REASON_EDITED_AFTER_COMMIT
                continue
            if row.classification == CLASS_NEW:
                _rollback_new(db, batch, row, voter, skipped)
            elif row.classification == CLASS_DELETED_EXISTING:
                _rollback_restore(db, batch, row, voter, skipped)
            elif row.classification == CLASS_MISSING:
                _rollback_missing(db, batch, row, voter, skipped)
            elif row.classification == CLASS_MATCHED_CHANGED:
                _rollback_matched(db, batch, row, voter, skipped)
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


_skip_entry = skip_entry
