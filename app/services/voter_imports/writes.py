"""CAS voter writes used by import apply and rollback."""

from __future__ import annotations

from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.constants import DATA_FIELDS
from app.models import Voter
from app.services.revision import allocate_revision
from app.services.voter_imports.util import now


def cas_update_voter(
    db: Session,
    voter: Voter,
    *,
    expected_revision: int,
    payload: dict[str, Any],
    source_id: str | None,
    clear_deleted: bool = False,
    new_revision: int | None = None,
) -> int | None:
    """Apply field updates only if revision still matches. Returns new revision or None.

    ``expected_revision`` is required — callers must pass the revision they observed.
    ``clear_deleted`` clears soft-delete only — never clears ``hard_deleted_at``.
    """
    if expected_revision is None:
        raise ValueError("expected_revision is required for cas_update_voter")
    values: dict[str, Any] = {
        "updated_at": now(),
        "source_id": source_id,
    }
    for field, value in payload.items():
        if field.startswith("_") or field == "voter_id" or field not in DATA_FIELDS:
            continue
        values[field] = value
    if clear_deleted:
        # Soft-delete restore only — never clear hard_deleted_at.
        values["deleted_at"] = None
    new_rev = new_revision if new_revision is not None else allocate_revision(db)
    values["revision"] = new_rev
    result = db.execute(
        update(Voter)
        .where(Voter.voter_id == voter.voter_id, Voter.revision == expected_revision)
        .values(**values)
    )
    if result.rowcount != 1:
        return None
    for key, value in values.items():
        setattr(voter, key, value)
    return new_rev


def create_voter_from_payload(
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
    # New inserts only — never used to revive a hard-deleted row.
    voter.hard_deleted_at = None
    for field in DATA_FIELDS:
        setattr(voter, field, payload.get(field))
    voter.revision = revision if revision is not None else allocate_revision(db)
    return voter


# Back-compat aliases used by older call sites / patches.
_cas_update_voter = cas_update_voter
_create_voter_from_payload = create_voter_from_payload
