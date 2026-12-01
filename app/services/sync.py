"""Pull changes since a revision and push batched offline edits.

Conflict policy (also documented in docs/SYNC.md):
- A change that carries base_revision is a conflict when the server row has moved past it.
- Without base_revision (or when it is current): last-write-wins by updated_at.
- Every change runs in its own savepoint, so one rejected change never rolls back the batch.
- The server assigns a new revision only when a change is stored.
- Equal timestamps with the same content are an idempotent replay.
- Equal timestamps with different content keep the server row.
- voter_id is the primary key: a change for an existing voter_id is a merge, never a clash.
- Soft delete (deleted=true from any role) keeps every field and sets deleted_at.
  A newer non-delete change for a soft-deleted row is a restore: only manager and admin may
  restore. Hard delete is not available through sync.
- A hard-deleted row (personal fields stripped, hard_deleted_at set) cannot be restored. A
  newer non-delete change for it creates a new record under the same voter_id.
- A pre-PR-19 tombstone (soft-deleted, fields already stripped, no hard_deleted_at) cannot be
  restored either: a newer non-delete change is refused with status forbidden for every role
  and nothing is written.
- A change whose voter_id is not valid is reported as validation_error and not applied.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.constants import DATA_FIELDS, SYNC_BATCH_LIMIT
from app.errors import ServiceError
from app.models import User, Voter
from app.permissions import (
    can_edit_all_fields,
    can_restore,
    can_review_deleted,
    needs_voter_approval,
)
from app.schemas import (
    SyncChange,
    SyncPullResponse,
    SyncPushRequest,
    SyncPushResponse,
    SyncResult,
    VoterPublic,
    VoterWrite,
)
from app.services import approvals as approval_svc
from app.services.revision import (
    advance_pull_high_water,
    allocate_revision,
    current_revision,
    pull_high_water_revision,
)
from app.services.voters import (
    UNRECOVERABLE_RESTORE_MESSAGE,
    disallowed_changes,
    forbidden_fields_message,
    is_unrecoverable_soft_delete,
    normalize_voter_id,
    voter_to_public,
)
from app.validation import canonical_voter_id, check_client_timestamp, dump_dt, parse_dt

logger = logging.getLogger("nathavaram.sync")

RESTORE_FORBIDDEN_MESSAGE = (
    "Your role cannot restore deleted voters; ask a manager or admin to restore this voter."
)


def _server_time() -> str:
    return dump_dt(datetime.now(timezone.utc))


def _tombstone(public: VoterPublic) -> VoterPublic:
    """Strip personal fields, keeping only the key, timestamps, revision and delete markers."""
    cleared = {
        field: None
        for field in DATA_FIELDS
        if field not in {"voter_id", "first_name", "is_local"}
    }
    return public.model_copy(update={**cleared, "first_name": "", "is_local": False})


def _visible_record(voter: Voter, user: User) -> VoterPublic:
    """The row as `user` may see it. A soft-deleted row is a tombstone unless the user can review
    deleted voters (manager and admin). Hard-deleted rows are already stripped in storage."""
    public = voter_to_public(voter)
    if voter.deleted_at is None or can_review_deleted(user):
        return public
    return _tombstone(public)


def pull_changes(db: Session, since: int, limit: int, user: User) -> SyncPullResponse:
    if since < 0:
        since = 0
    if limit < 1:
        limit = 1
    if limit > 1000:
        limit = 1000
    rows = list(
        db.scalars(
            select(Voter)
            .where(Voter.revision > since)
            .order_by(Voter.revision.asc())
            .limit(limit + 1)
        ).all()
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    return SyncPullResponse(
        server_time=_server_time(),
        # Never advertise a cursor past committed voter revisions (import allocate/apply).
        server_revision=pull_high_water_revision(db),
        since=since,
        has_more=has_more,
        changes=[_visible_record(row, user) for row in page],
    )


def push_changes(db: Session, body: SyncPushRequest, user: User) -> SyncPushResponse:
    """Apply a device batch as `user`. Field and restore rules follow the user's role."""
    if len(body.changes) > SYNC_BATCH_LIMIT:
        raise ServiceError(f"A sync batch can contain at most {SYNC_BATCH_LIMIT} changes", 422)
    results: list[SyncResult] = []
    for change in body.changes:
        results.append(_apply_guarded(db, change, body.device_id, user))
    advance_pull_high_water(db)
    db.commit()
    return SyncPushResponse(
        server_time=_server_time(),
        server_revision=pull_high_water_revision(db),
        results=results,
    )


def _apply_guarded(db: Session, change: SyncChange, device_id: str, user: User) -> SyncResult:
    """Apply one change inside a savepoint; a failure rejects only this change, never the batch."""
    key = normalize_voter_id(change.voter_id) if change.voter_id else ""
    try:
        with db.begin_nested():
            return _apply_one(db, change, device_id, user)
    except IntegrityError:
        # Either a voter_id insert race, or the one-pending-per-voter unique index.
        # Savepoint is rolled back here; safe to read again. Lookups below must not escape
        # item isolation (#72) — wrap so a follow-on fault becomes server_error for this item.
        try:
            key = normalize_voter_id(change.voter_id)
            pending = approval_svc.find_pending_for_voter(db, key or None)
            if pending is not None:
                return _pending_exists_result(
                    db, key, user, approval_svc.PENDING_EXISTS_MESSAGE
                )
            winner = db.get(Voter, key)
            return SyncResult(
                voter_id=key,
                status="conflict",
                message="Another change for this VoterId was stored first",
                server_revision=winner.revision if winner is not None else None,
                server_record=_visible_record(winner, user) if winner is not None else None,
            )
        except Exception as exc:
            correlation_id = uuid.uuid4().hex
            logger.error(
                "Sync server_error operation=push_change_integrity_followup "
                "exc_type=%s correlation_id=%s",
                type(exc).__name__,
                correlation_id,
            )
            return SyncResult(
                voter_id=key or normalize_voter_id(change.voter_id),
                status="server_error",
                message="Temporary server error; retry this change",
            )
    except ServiceError as exc:
        voter_id = key or normalize_voter_id(change.voter_id)
        # Every pending-conflict path returns pending_exists (non-retryable), even when
        # there is no voter row yet (pending create for a new voter_id).
        if exc.field == approval_svc.PENDING_EXISTS_FIELD:
            return _pending_exists_result(db, voter_id, user, exc.message)
        existing = db.get(Voter, voter_id) if voter_id else None
        if existing is not None:
            return _forbidden(existing, user, exc.message)
        return SyncResult(
            voter_id=voter_id,
            status="forbidden" if exc.status_code in {403, 409} else "validation_error",
            message=exc.message,
        )
    except SQLAlchemyError as exc:
        # Database faults are not validation errors; the client should retry.
        # Never log row values, voter ids, or exception messages (may embed SQL params).
        correlation_id = uuid.uuid4().hex
        logger.error(
            "Sync server_error operation=push_change exc_type=%s correlation_id=%s",
            type(exc).__name__,
            correlation_id,
        )
        return SyncResult(
            voter_id=key or normalize_voter_id(change.voter_id),
            status="server_error",
            message="Temporary server error; retry this change",
        )
    except Exception as exc:
        # Unexpected non-DB faults must not 500 the whole batch. Mapped to server_error so the
        # phone keeps the draft dirty and retries. Deterministic bugs will retry forever until
        # fixed — operators watch logs for operation=push_change_unexpected + exc_type +
        # correlation_id (PII-free). SQLAlchemyError stays on its own branch above.
        correlation_id = uuid.uuid4().hex
        logger.error(
            "Sync server_error operation=push_change_unexpected exc_type=%s correlation_id=%s",
            type(exc).__name__,
            correlation_id,
        )
        return SyncResult(
            voter_id=key or normalize_voter_id(change.voter_id),
            status="server_error",
            message="Temporary server error; retry this change",
        )


def _stale_base(existing: Voter, base_revision: int | None) -> bool:
    return base_revision is not None and existing.revision > base_revision


def _forbidden(existing: Voter, user: User, message: str) -> SyncResult:
    """Sync analogue of HTTP 403: this change is refused and nothing is written."""
    return SyncResult(
        voter_id=existing.voter_id,
        status="forbidden",
        message=message,
        server_revision=existing.revision,
        server_record=_visible_record(existing, user),
    )


def _pending_exists_result(
    db: Session, voter_id: str, user: User, message: str
) -> SyncResult:
    """pending_exists for any collision, with or without an existing voter row.

    Include ``change_request_id`` only when the blocking request belongs to the caller
    (or the caller is a Manager/Admin). Never leak another user's request id.
    """
    pending = approval_svc.find_pending_for_voter(db, voter_id or None)
    existing = db.get(Voter, voter_id) if voter_id else None
    request_id = None
    if pending is not None:
        if pending.submitted_by == user.id or approval_svc.can_approve_changes(user):
            request_id = pending.id
    return SyncResult(
        voter_id=voter_id,
        status="pending_exists",
        message=message,
        server_revision=existing.revision if existing is not None else None,
        server_record=_visible_record(existing, user) if existing is not None else None,
        change_request_id=request_id,
    )


def _pending_approval(
    voter_id: str,
    user: User,
    request_id: int,
    *,
    existing: Voter | None = None,
) -> SyncResult:
    """User change queued for review. Nothing written to voters; treat like forbidden on device."""
    return SyncResult(
        voter_id=voter_id,
        status="pending_approval",
        message=approval_svc.SUBMITTED_MESSAGE,
        server_revision=existing.revision if existing is not None else None,
        server_record=_visible_record(existing, user) if existing is not None else None,
        change_request_id=request_id,
    )


def _apply_one(db: Session, change: SyncChange, device_id: str, user: User) -> SyncResult:
    try:
        voter_key = canonical_voter_id(change.voter_id)
    except ValueError as exc:
        return SyncResult(
            voter_id=normalize_voter_id(change.voter_id),
            status="validation_error",
            message=f"voter_id: {exc}",
        )
    try:
        incoming = check_client_timestamp(change.updated_at)
    except ValueError as exc:
        return SyncResult(voter_id=voter_key, status="validation_error", message=str(exc))

    existing = db.get(Voter, voter_key)
    if change.deleted:
        return _apply_delete(
            db, voter_key, existing, incoming, device_id, change.base_revision, user
        )

    try:
        snapshot = VoterWrite.model_validate(
            change.model_dump(exclude={"deleted", "base_revision", "created_at", "updated_at"})
        )
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = first.get("loc") or ()
        field = str(loc[-1]) if loc else "record"
        return SyncResult(
            voter_id=voter_key,
            status="validation_error",
            message=f"{field}: {first['msg']}",
        )

    if existing is None:
        created = dump_dt(incoming)
        if change.created_at is not None:
            try:
                created = dump_dt(check_client_timestamp(change.created_at))
            except ValueError as exc:
                return SyncResult(voter_id=voter_key, status="validation_error", message=str(exc))
        if needs_voter_approval(user):
            try:
                row = approval_svc.submit_create(db, snapshot, user, commit=False)
            except ServiceError as exc:
                # Pending create for a voter_id with no row yet must be pending_exists
                # (non-retryable), never forbidden — otherwise the phone re-pushes forever.
                if exc.field == approval_svc.PENDING_EXISTS_FIELD:
                    return _pending_exists_result(db, voter_key, user, exc.message)
                return SyncResult(
                    voter_id=voter_key,
                    status="forbidden" if exc.status_code in {403, 409} else "validation_error",
                    message=exc.message,
                )
            return _pending_approval(voter_key, user, row.id)
        voter = Voter(
            voter_id=voter_key,
            created_at=created,
            updated_at=dump_dt(incoming),
            source_id=device_id,
            revision=0,
            deleted_at=None,
        )
        _write_snapshot(voter, snapshot)
        voter.revision = allocate_revision(db)
        db.add(voter)
        db.flush()
        return SyncResult(
            voter_id=voter_key,
            status="applied",
            server_revision=voter.revision,
            server_record=_visible_record(voter, user),
        )

    return _merge_existing(db, existing, snapshot, incoming, device_id, change.base_revision, user)


def _apply_delete(
    db: Session,
    record_id: str,
    existing: Voter | None,
    incoming: datetime,
    device_id: str,
    base_revision: int | None,
    user: User,
) -> SyncResult:
    """Soft delete: keep every field, set deleted_at. Any role may do this."""
    if existing is None:
        return SyncResult(
            voter_id=record_id,
            status="applied",
            message="No server record; delete ignored",
            server_revision=None,
            server_record=None,
        )
    if existing.hard_deleted_at is not None:
        return SyncResult(
            voter_id=record_id,
            status="applied",
            message="Already permanently deleted",
            server_revision=existing.revision,
            server_record=_visible_record(existing, user),
        )
    stored = parse_dt(existing.updated_at)
    if incoming < stored:
        return _conflict(existing, user, "Server record is newer")
    if incoming == stored and existing.deleted_at is not None:
        return SyncResult(
            voter_id=record_id,
            status="applied",
            message="Already deleted",
            server_revision=existing.revision,
            server_record=_visible_record(existing, user),
        )
    if incoming == stored and existing.deleted_at is None:
        return _conflict(existing, user, "Server record has the same updated_at and is still active")
    if existing.deleted_at is None and _stale_base(existing, base_revision):
        return _conflict(existing, user, "Server record changed after base_revision")
    if needs_voter_approval(user):
        try:
            row = approval_svc.submit_delete(db, record_id, user, commit=False)
        except ServiceError as exc:
            if exc.field == approval_svc.PENDING_EXISTS_FIELD:
                return _pending_exists_result(db, record_id, user, exc.message)
            return _forbidden(existing, user, exc.message)
        return _pending_approval(record_id, user, row.id, existing=existing)
    stamp = dump_dt(incoming)
    existing.deleted_at = stamp
    existing.updated_at = stamp
    existing.source_id = device_id
    existing.revision = allocate_revision(db)
    db.flush()
    return SyncResult(
        voter_id=record_id,
        status="applied",
        server_revision=existing.revision,
        server_record=_visible_record(existing, user),
    )


def _merge_existing(
    db: Session,
    existing: Voter,
    snapshot: VoterWrite,
    incoming: datetime,
    device_id: str,
    base_revision: int | None,
    user: User,
) -> SyncResult:
    stored = parse_dt(existing.updated_at)
    if incoming < stored:
        return _conflict(existing, user, "Server record is newer")
    if incoming == stored:
        if _same_content(existing, snapshot, deleted=False):
            return SyncResult(
                voter_id=existing.voter_id,
                status="applied",
                message="Already stored",
                server_revision=existing.revision,
                server_record=_visible_record(existing, user),
            )
        return _conflict(existing, user, "Server record has the same updated_at and different content")
    if _stale_base(existing, base_revision):
        return _conflict(existing, user, "Server record changed after base_revision")

    # Stale and replayed changes were handled above, so only a genuine edit reaches this point.
    if is_unrecoverable_soft_delete(existing):
        # Its personal fields were removed before soft delete kept them: nothing to restore.
        return _forbidden(existing, user, UNRECOVERABLE_RESTORE_MESSAGE)
    if existing.hard_deleted_at is not None:
        # Personal data is gone and cannot come back: this is a new record under the same key.
        existing.created_at = dump_dt(incoming)
    else:
        if existing.deleted_at is not None:
            if not can_restore(user):
                return _forbidden(existing, user, RESTORE_FORBIDDEN_MESSAGE)
            existing.created_at = dump_dt(incoming)  # a restored row is a new voter, as on create
        if not can_edit_all_fields(user):
            # Values equal to the stored ones are ignored: only real changes are refused.
            blocked = disallowed_changes(existing, {f: getattr(snapshot, f) for f in DATA_FIELDS})
            if blocked:
                return _forbidden(existing, user, forbidden_fields_message(blocked))
    if needs_voter_approval(user):
        # Soft-deleted revive is a restore: users cannot queue that (submit_create path
        # already refuses soft-deleted ids; keep the same rule here).
        if existing.deleted_at is not None:
            return _forbidden(existing, user, RESTORE_FORBIDDEN_MESSAGE)
        try:
            values = {field: getattr(snapshot, field) for field in DATA_FIELDS}
            row = approval_svc.submit_update(
                db, existing.voter_id, values, user, all_fields=False, commit=False
            )
        except ServiceError as exc:
            if exc.field == approval_svc.PENDING_EXISTS_FIELD:
                return _pending_exists_result(db, existing.voter_id, user, exc.message)
            return _forbidden(existing, user, exc.message)
        return _pending_approval(existing.voter_id, user, row.id, existing=existing)
    _write_snapshot(existing, snapshot)
    existing.deleted_at = None
    existing.hard_deleted_at = None
    existing.updated_at = dump_dt(incoming)
    existing.source_id = device_id
    existing.revision = allocate_revision(db)
    db.flush()
    return SyncResult(
        voter_id=existing.voter_id,
        status="applied",
        server_revision=existing.revision,
        server_record=_visible_record(existing, user),
    )


def _write_snapshot(voter: Voter, snapshot: VoterWrite) -> None:
    for field in DATA_FIELDS:
        setattr(voter, field, getattr(snapshot, field))


def _same_content(voter: Voter, snapshot: VoterWrite, *, deleted: bool) -> bool:
    if (voter.deleted_at is not None) != deleted:
        return False
    for field in DATA_FIELDS:
        if getattr(voter, field) != getattr(snapshot, field):
            return False
    return True


def _conflict(existing: Voter, user: User, message: str) -> SyncResult:
    return SyncResult(
        voter_id=existing.voter_id,
        status="conflict",
        message=message,
        server_revision=existing.revision,
        server_record=_visible_record(existing, user),
    )
