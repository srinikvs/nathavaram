"""Voter change-request workflow: users submit, managers/admins approve or reject.

Requests are append-only for audit: status moves to approved / rejected / cancelled, never
deleted. Approval applies the payload to voters in one transaction with the same validation
as a direct edit (Local default, mobile normalization, soft-delete semantics).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.constants import DATA_FIELDS, LABEL_BY_FIELD
from app.errors import ServiceError
from app.models import User, Voter, VoterChangeRequest
from app.permissions import can_approve_voter_changes, can_edit_all_fields, needs_voter_approval
from app.schemas import VoterPatch, VoterWrite
from app.services.issues import mask_issue_mobile
from app.services.revision import allocate_revision
from app.services.voters import (
    apply_write,
    disallowed_changes,
    duplicate_voter_id_error,
    ensure_user_may_change,
    ensure_voter_id_unchanged,
    forbidden_fields_message,
    get_active,
    is_unrecoverable_soft_delete,
    normalize_voter_id,
    soft_delete_voter,
    UNRECOVERABLE_VOTER_ID_MESSAGE,
    SOFT_DELETED_VOTER_ID_MESSAGE,
)
from app.validation import dump_dt, local_label, parse_dt

logger = logging.getLogger("nathavaram.approvals")

ACTION_UPDATE = "update"
ACTION_CREATE = "create"
ACTION_DELETE = "delete"
ACTIONS = frozenset({ACTION_UPDATE, ACTION_CREATE, ACTION_DELETE})

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_CANCELLED = "cancelled"
STATUSES = frozenset({STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED, STATUS_CANCELLED})

# Flash / API copy aligned with the approval workflow diagram.
SUBMITTED_MESSAGE = "Submitted for approval"
PENDING_STATUS_LABEL = "Pending Approval"
APPROVE_LABEL = "Approve"
REJECT_LABEL = "Reject"
ROLE_SUBMITTER_LABEL = "User / Data Entry"
ROLE_REVIEWER_LABEL = "Manager / Super Admin"
APPROVAL_REQUEST_CREATED = "Approval Request Created"
PENDING_EXISTS_MESSAGE = (
    "This voter already has a Pending Approval request. Cancel it or wait for a "
    "Manager / Super Admin to review before submitting another."
)
STALE_MESSAGE = (
    "This request is out of date: the voter changed after it was submitted. "
    "Reject it and ask the User / Data Entry to re-check, or cancel and resubmit."
)
REJECT_REASON_REQUIRED = "A rejection reason is required"
REVIEW_NOTE_MAX = 2000
NOT_PENDING_MESSAGE = "Only a Pending Approval request can be reviewed or cancelled"
ALREADY_REVIEWED_MESSAGE = (
    "This request was already reviewed by someone else. Refresh and check its status."
)
OWN_REQUESTS_ONLY = "You can only view or cancel your own change requests"
REVIEWER_REQUIRED = "Manager / Super Admin role required to review change requests"
# Client-facing outcome for submit responses (DB status stays `pending`).
SUBMIT_STATUS = "pending_approval"
SCRUBBED_MARKER = {"_scrubbed": True, "note": "voter hard-deleted"}
SCRUBBED_MESSAGE = "This change request was scrubbed after the voter was permanently deleted"
HARD_DELETE_CANCEL_NOTE = "Cancelled: voter permanently deleted"
PENDING_EXISTS_FIELD = "pending_exists"
# Non-user actor recorded when hard-delete cancels/scrubs pending requests.
SYSTEM_REVIEWER_ID = "system"
# Prefix for retention-hashed voter_id values (never a raw EPIC after scrub).
HASHED_VOTER_ID_PREFIX = "h:"


def retention_hash_salt(secret_key: str) -> str:
    """Derive a dedicated retention HMAC key from SECRET_KEY (#73 M3)."""
    return hmac.new(
        secret_key.encode("utf-8"),
        b"retention-v1",
        hashlib.sha256,
    ).hexdigest()


def hash_voter_id_for_retention(voter_id: str, salt: str) -> str:
    """Salted HMAC of voter_id for retention scrub — irreversible audit token."""
    digest = hmac.new(
        salt.encode("utf-8"),
        normalize_voter_id(voter_id).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    return f"{HASHED_VOTER_ID_PREFIX}{digest}"


def _now() -> str:
    return dump_dt(datetime.now(timezone.utc))


def needs_approval(user: User) -> bool:
    """Regular users queue changes; managers and admins (owner included) write voters directly."""
    return needs_voter_approval(user)


def can_approve_changes(user: User) -> bool:
    """Alias of permissions.can_approve_voter_changes (single source of truth)."""
    return can_approve_voter_changes(user)


def is_scrubbed_payload(payload: dict[str, Any]) -> bool:
    return bool(payload.get("_scrubbed"))


def snapshot_voter(voter: Voter) -> dict[str, Any]:
    return {field: getattr(voter, field) for field in DATA_FIELDS}


def _encode(data: dict[str, Any] | None) -> str:
    return json.dumps(data if data is not None else {}, ensure_ascii=False, sort_keys=True)


def _decode(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ServiceError("Corrupt change request payload", 500) from exc
    if not isinstance(value, dict):
        raise ServiceError("Corrupt change request payload", 500)
    return value


def mask_field_value(field: str, value: Any) -> Any:
    """Mask a single field value for API/UI output (mobile → last 4 only)."""
    if field == "mobile":
        if value is None or value == "":
            return value
        if not isinstance(value, str):
            return value
        return mask_issue_mobile(value)
    return value


def mask_change_values(values: dict[str, Any]) -> dict[str, Any]:
    """Copy of field values with mobile masked for display/JSON (stored values stay full)."""
    return {key: mask_field_value(key, val) for key, val in values.items()}


def display_value(field: str, value: Any) -> str:
    if field == "is_local":
        if value is None or value == "":
            return "—"
        return local_label(bool(value))
    if field == "mobile":
        masked = mask_field_value("mobile", value)
        return masked if masked else "—"
    if value is None or value == "":
        return "—"
    return str(value)


def normalize_review_note(reason: str) -> str:
    note = (reason or "").strip()
    if not note:
        raise ServiceError(REJECT_REASON_REQUIRED, 400, "review_note")
    if len(note) > REVIEW_NOTE_MAX:
        raise ServiceError(
            f"Rejection reason must be at most {REVIEW_NOTE_MAX} characters",
            400,
            "review_note",
        )
    return note


def scrub_change_requests_for_voters(
    db: Session, voter_ids: list[str], *, hash_salt: str | None = None
) -> int:
    """Strip PII from payload/snapshot/review_note. Cancels any still-pending requests.

    When ``hash_salt`` is set, replaces raw ``voter_id`` with a salted HMAC token.
    """
    ids = [normalize_voter_id(v) for v in voter_ids if v]
    if not ids:
        return 0
    rows = list(
        db.scalars(select(VoterChangeRequest).where(VoterChangeRequest.voter_id.in_(ids))).all()
    )
    scrubbed = _encode(SCRUBBED_MARKER)
    now = _now()
    for row in rows:
        row.payload_json = scrubbed
        row.snapshot_json = scrubbed
        if hash_salt and row.voter_id and not str(row.voter_id).startswith(HASHED_VOTER_ID_PREFIX):
            row.voter_id = hash_voter_id_for_retention(row.voter_id, hash_salt)
        if row.status == STATUS_PENDING:
            row.status = STATUS_CANCELLED
            row.reviewed_at = now
            row.reviewed_by = SYSTEM_REVIEWER_ID
            row.review_note = HARD_DELETE_CANCEL_NOTE
        else:
            row.review_note = None
    return len(rows)


RETENTION_SCRUB_BATCH = 200


def _voter_is_deleted_for_retention_hash(db: Session, voter_id: str) -> bool:
    """True when the voter row is soft- or hard-deleted (safe to hash the EPIC)."""
    key = normalize_voter_id(voter_id)
    if not key or key.startswith(HASHED_VOTER_ID_PREFIX):
        return False
    voter = db.get(Voter, key)
    return voter is not None and voter.deleted_at is not None


def scrub_expired_decided_requests(
    db: Session,
    retention_days: int,
    *,
    should_stop: Callable[[], bool] | None = None,
    hash_salt: str | None = None,
) -> int:
    """Scrub payload/snapshot PII on decided requests older than retention_days.

    Keeps audit metadata. When ``hash_salt`` is set, replaces raw ``voter_id`` with a
    salted HMAC (see ``hash_voter_id_for_retention``). Processes in id-keyset batches.
    ``should_stop`` (optional) is checked between batches so lifespan shutdown can interrupt
    a long scrub before the DB engine is disposed.
    """
    if retention_days < 1:
        return 0
    if hash_salt is None:
        from app.config import load_settings

        hash_salt = retention_hash_salt(load_settings().secret_key)
    cutoff = dump_dt(datetime.now(timezone.utc) - timedelta(days=retention_days))
    scrubbed = _encode(SCRUBBED_MARKER)
    count = 0
    after_id = 0
    while True:
        if should_stop is not None and should_stop():
            break
        rows = list(
            db.scalars(
                select(VoterChangeRequest)
                .where(
                    VoterChangeRequest.id > after_id,
                    VoterChangeRequest.status.in_(
                        (STATUS_APPROVED, STATUS_REJECTED, STATUS_CANCELLED)
                    ),
                    func.coalesce(
                        VoterChangeRequest.reviewed_at, VoterChangeRequest.submitted_at
                    )
                    < cutoff,
                    # Skip rows already retention-/hard-delete scrubbed.
                    VoterChangeRequest.payload_json != scrubbed,
                )
                .order_by(VoterChangeRequest.id.asc())
                .limit(RETENTION_SCRUB_BATCH)
            ).all()
        )
        if not rows:
            break
        batch = 0
        for row in rows:
            after_id = row.id
            try:
                payload = _decode(row.payload_json)
            except ServiceError:
                payload = {}
            if is_scrubbed_payload(payload):
                continue
            row.payload_json = scrubbed
            row.snapshot_json = scrubbed
            # Free-text review notes can hold names/mobiles; clear with the payloads.
            row.review_note = None
            # Hash voter_id only when the voter is soft-/hard-deleted (#74 M3).
            if (
                row.voter_id
                and not str(row.voter_id).startswith(HASHED_VOTER_ID_PREFIX)
                and _voter_is_deleted_for_retention_hash(db, row.voter_id)
            ):
                row.voter_id = hash_voter_id_for_retention(row.voter_id, hash_salt)
            batch += 1
        if batch:
            db.commit()
            count += batch
        if len(rows) < RETENTION_SCRUB_BATCH:
            break
    if count:
        logger.info(
            "Scrubbed PII from %s decided change requests older than %s days",
            count,
            retention_days,
        )
    return count


def changed_fields(voter: Voter, values: dict[str, Any]) -> dict[str, Any]:
    """Subset of `values` that actually differ from the stored voter row."""
    out: dict[str, Any] = {}
    for field, value in values.items():
        if field not in DATA_FIELDS or field == "voter_id":
            continue
        if getattr(voter, field) != value:
            out[field] = value
    return out


def find_pending_for_voter(db: Session, voter_id: str | None) -> VoterChangeRequest | None:
    if not voter_id:
        return None
    key = normalize_voter_id(voter_id)
    return db.scalars(
        select(VoterChangeRequest).where(
            VoterChangeRequest.voter_id == key,
            VoterChangeRequest.status == STATUS_PENDING,
        )
    ).first()


def ensure_no_pending(db: Session, voter_id: str | None) -> None:
    if find_pending_for_voter(db, voter_id) is not None:
        raise ServiceError(PENDING_EXISTS_MESSAGE, 409, PENDING_EXISTS_FIELD)


def _add_request(
    db: Session,
    *,
    voter_id: str | None,
    action: str,
    payload: dict[str, Any],
    snapshot: dict[str, Any],
    user: User,
    commit: bool = True,
) -> VoterChangeRequest:
    ensure_no_pending(db, voter_id)
    row = VoterChangeRequest(
        voter_id=normalize_voter_id(voter_id) if voter_id else None,
        action=action,
        payload_json=_encode(payload),
        snapshot_json=_encode(snapshot),
        status=STATUS_PENDING,
        submitted_by=user.id,
        submitted_at=_now(),
    )
    db.add(row)
    try:
        if commit:
            db.commit()
            db.refresh(row)
        else:
            db.flush()
    except IntegrityError as exc:
        # One-pending-per-voter race (unique index).
        if commit:
            db.rollback()
            raise ServiceError(PENDING_EXISTS_MESSAGE, 409, PENDING_EXISTS_FIELD) from exc
        # Sync applies inside a savepoint: re-raise so the savepoint rolls back cleanly,
        # then _apply_guarded maps the race to pending_exists. Converting to ServiceError
        # here would leave the nested txn aborted and turn follow-up SELECTs into server_error.
        raise
    return row


def submit_create(
    db: Session, data: VoterWrite, user: User, *, commit: bool = True
) -> VoterChangeRequest:
    """Queue a create. Does not touch voters. Rejects when the VoterId is already active."""
    existing = db.get(Voter, data.voter_id)
    if existing is not None and existing.deleted_at is None:
        raise duplicate_voter_id_error(data.voter_id)
    if existing is not None and is_unrecoverable_soft_delete(existing):
        raise ServiceError(UNRECOVERABLE_VOTER_ID_MESSAGE, 409, "voter_id")
    if existing is not None and existing.hard_deleted_at is None:
        # Soft-deleted but restorable: create-as-restore needs a manager; users may not queue it.
        raise ServiceError(SOFT_DELETED_VOTER_ID_MESSAGE, 409, "voter_id")
    payload = {field: getattr(data, field) for field in DATA_FIELDS}
    return _add_request(
        db,
        voter_id=data.voter_id,
        action=ACTION_CREATE,
        payload=payload,
        snapshot={},
        user=user,
        commit=commit,
    )


def submit_update(
    db: Session,
    voter_id: str,
    values: dict[str, Any],
    user: User,
    *,
    all_fields: bool,
    commit: bool = True,
) -> VoterChangeRequest:
    """Queue an update from a partial or full set of validated field values."""
    voter = get_active(db, voter_id)
    changes = dict(values)
    if "voter_id" in changes:
        ensure_voter_id_unchanged(voter, changes.pop("voter_id"))
    if not all_fields:
        ensure_user_may_change(voter, changes)
    payload = changed_fields(voter, changes)
    if not payload:
        raise ServiceError("No changes to submit", 400)
    return _add_request(
        db,
        voter_id=voter.voter_id,
        action=ACTION_UPDATE,
        payload=payload,
        snapshot=snapshot_voter(voter),
        user=user,
        commit=commit,
    )


def submit_replace(
    db: Session,
    voter_id: str,
    data: VoterWrite,
    user: User,
    *,
    all_fields: bool,
    commit: bool = True,
) -> VoterChangeRequest:
    """Queue a full-row web form replace as an update of only the fields that differ."""
    values = {field: getattr(data, field) for field in DATA_FIELDS}
    return submit_update(
        db, voter_id, values, user, all_fields=all_fields, commit=commit
    )


def submit_delete(
    db: Session, voter_id: str, user: User, *, commit: bool = True
) -> VoterChangeRequest:
    voter = get_active(db, voter_id)
    return _add_request(
        db,
        voter_id=voter.voter_id,
        action=ACTION_DELETE,
        payload={},
        snapshot=snapshot_voter(voter),
        user=user,
        commit=commit,
    )


def get_request(db: Session, request_id: int) -> VoterChangeRequest:
    row = db.get(VoterChangeRequest, request_id)
    if row is None:
        raise ServiceError("Change request not found", 404)
    return row


def ensure_can_view(row: VoterChangeRequest, user: User) -> None:
    if can_approve_changes(user):
        return
    if row.submitted_by != user.id:
        raise ServiceError(OWN_REQUESTS_ONLY, 403)


def ensure_can_cancel(row: VoterChangeRequest, user: User) -> None:
    # Ownership / reviewer check first so non-owners never learn status via 409.
    if row.submitted_by != user.id and not can_approve_changes(user):
        raise ServiceError(OWN_REQUESTS_ONLY, 403)
    if row.status != STATUS_PENDING:
        raise ServiceError(NOT_PENDING_MESSAGE, 409)


def cancel_request(db: Session, request_id: int, user: User) -> VoterChangeRequest:
    row = get_request(db, request_id)
    ensure_can_cancel(row, user)
    note = row.review_note or "Cancelled by submitter"
    claimed = db.execute(
        update(VoterChangeRequest)
        .where(
            VoterChangeRequest.id == request_id,
            VoterChangeRequest.status == STATUS_PENDING,
        )
        .values(
            status=STATUS_CANCELLED,
            reviewed_by=user.id,
            reviewed_at=_now(),
            review_note=note,
        )
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise ServiceError(ALREADY_REVIEWED_MESSAGE, 409)
    _bump_voter_revision_after_decision(db, row)
    db.commit()
    db.refresh(row)
    return row


def stale_conflicts(row: VoterChangeRequest, voter: Voter | None) -> list[dict[str, Any]]:
    """Fields whose current value no longer matches the snapshot for a proposed change."""
    payload = _decode(row.payload_json)
    snapshot = _decode(row.snapshot_json)
    conflicts: list[dict[str, Any]] = []

    if is_scrubbed_payload(payload) or is_scrubbed_payload(snapshot):
        conflicts.append(
            {
                "field": "voter_id",
                "label": LABEL_BY_FIELD["voter_id"],
                "snapshot": None,
                "current": voter.voter_id if voter is not None else None,
                "proposed": row.voter_id,
            }
        )
        return conflicts

    if row.action == ACTION_CREATE:
        # Block when the id now exists as an active or soft-deleted row (would overwrite /
        # resurrect). A hard-deleted row may still be approved as a brand-new record.
        if voter is not None and voter.hard_deleted_at is None:
            conflicts.append(
                {
                    "field": "voter_id",
                    "label": LABEL_BY_FIELD["voter_id"],
                    "snapshot": snapshot.get("voter_id"),
                    "current": voter.voter_id,
                    "proposed": payload.get("voter_id") or row.voter_id,
                }
            )
        return conflicts

    if voter is None:
        conflicts.append(
            {
                "field": "voter_id",
                "label": LABEL_BY_FIELD["voter_id"],
                "snapshot": snapshot.get("voter_id"),
                "current": None,
                "proposed": payload.get("voter_id") or row.voter_id,
            }
        )
        return conflicts

    # Update/delete onto a soft- or hard-deleted voter is stale (do not fail later with 404).
    if voter.deleted_at is not None and row.action in {ACTION_UPDATE, ACTION_DELETE}:
        conflicts.append(
            {
                "field": "deleted_at",
                "label": "Deleted",
                "snapshot": snapshot.get("deleted_at"),
                "current": voter.deleted_at,
                "proposed": payload.get("deleted_at") if row.action == ACTION_UPDATE else "delete",
            }
        )
        return conflicts

    if row.action == ACTION_DELETE:
        fields = list(DATA_FIELDS)
    else:
        fields = [f for f in payload if f in DATA_FIELDS]

    for field in fields:
        if field not in snapshot and row.action != ACTION_DELETE:
            continue
        expected = snapshot.get(field)
        current = getattr(voter, field)
        if expected != current:
            conflicts.append(
                {
                    "field": field,
                    "label": LABEL_BY_FIELD.get(field, field),
                    "snapshot": expected,
                    "current": current,
                    "proposed": payload.get(field),
                }
            )
    if row.action == ACTION_DELETE and voter.deleted_at is not None:
        conflicts.append(
            {
                "field": "deleted_at",
                "label": "Deleted",
                "snapshot": None,
                "current": voter.deleted_at,
                "proposed": "delete",
            }
        )
    return conflicts


def field_diffs(row: VoterChangeRequest) -> list[dict[str, Any]]:
    """Per-field old (snapshot) vs new (payload) for the detail view."""
    payload = _decode(row.payload_json)
    snapshot = _decode(row.snapshot_json)
    if row.action == ACTION_DELETE:
        fields = list(DATA_FIELDS)
        diffs = []
        for field in fields:
            diffs.append(
                {
                    "field": field,
                    "label": LABEL_BY_FIELD[field],
                    "old": snapshot.get(field),
                    "new": None if field != "voter_id" else snapshot.get(field),
                    "changed": field != "voter_id",
                }
            )
        return diffs
    if row.action == ACTION_CREATE:
        fields = list(DATA_FIELDS)
        return [
            {
                "field": field,
                "label": LABEL_BY_FIELD[field],
                "old": None,
                "new": payload.get(field),
                "changed": True,
            }
            for field in fields
        ]
    # update: show every field that appears in the payload
    diffs = []
    for field in DATA_FIELDS:
        if field not in payload:
            continue
        old = snapshot.get(field)
        new = payload.get(field)
        diffs.append(
            {
                "field": field,
                "label": LABEL_BY_FIELD[field],
                "old": old,
                "new": new,
                "changed": old != new,
            }
        )
    return diffs


def _username_map(db: Session, user_ids: set[str]) -> dict[str, str]:
    if not user_ids:
        return {}
    rows = db.scalars(select(User).where(User.id.in_(user_ids))).all()
    return {u.id: u.username for u in rows}


def _voter_deleted_at(db: Session, row: VoterChangeRequest) -> str | None:
    """``deleted_at`` of the linked voter, or None when missing / still active."""
    if not row.voter_id:
        return None
    voter = db.get(Voter, normalize_voter_id(row.voter_id))
    if voter is None:
        return None
    return voter.deleted_at


def _submitted_before_deletion(submitted_at: str, deleted_at: str) -> bool:
    """True when the request was filed before the voter was soft-/hard-deleted."""
    try:
        return parse_dt(submitted_at) < parse_dt(deleted_at)
    except (TypeError, ValueError):
        return True


def request_to_public(
    db: Session,
    row: VoterChangeRequest,
    *,
    viewer: User | None = None,
    usernames: dict[str, str] | None = None,
    deleted_voter_times: dict[str, str] | None = None,
) -> dict[str, Any]:
    names = usernames or _username_map(
        db, {row.submitted_by, *([row.reviewed_by] if row.reviewed_by else [])}
    )
    raw_payload = _decode(row.payload_json)
    raw_snapshot = _decode(row.snapshot_json)
    # Non-managers must not see personal fields of a soft-/hard-deleted voter via their
    # request (including creates that were approved then deleted). A create submitted
    # after a hard-delete tombstone keeps its payload (submitted_at >= deleted_at).
    if deleted_voter_times is not None:
        deleted_at = (
            deleted_voter_times.get(normalize_voter_id(row.voter_id)) if row.voter_id else None
        )
    else:
        deleted_at = _voter_deleted_at(db, row)
    # Redact by default unless the caller is explicitly Manager/Admin (#72).
    # viewer=None (internal/missing) also redacts when the voter is deleted.
    redact = (
        (viewer is None or not can_approve_changes(viewer))
        and deleted_at is not None
        and _submitted_before_deletion(row.submitted_at, deleted_at)
        and not is_scrubbed_payload(raw_payload)
    )
    if redact:
        return {
            "id": row.id,
            "voter_id": row.voter_id,
            "action": row.action,
            "payload": {},
            "snapshot": {},
            "status": row.status,
            "submitted_by": row.submitted_by,
            "submitted_by_username": names.get(row.submitted_by, row.submitted_by),
            "submitted_at": row.submitted_at,
            "reviewed_by": row.reviewed_by,
            "reviewed_by_username": _reviewer_username(names, row.reviewed_by),
            "reviewed_at": row.reviewed_at,
            # Free-text notes can hold names/mobiles — hide with the payload.
            "review_note": None,
            "diffs": [],
            "redacted": True,
        }
    payload = mask_change_values(raw_payload)
    snapshot = mask_change_values(raw_snapshot)
    return {
        "id": row.id,
        "voter_id": row.voter_id,
        "action": row.action,
        "payload": payload,
        "snapshot": snapshot,
        "status": row.status,
        "submitted_by": row.submitted_by,
        "submitted_by_username": names.get(row.submitted_by, row.submitted_by),
        "submitted_at": row.submitted_at,
        "reviewed_by": row.reviewed_by,
        "reviewed_by_username": _reviewer_username(names, row.reviewed_by),
        "reviewed_at": row.reviewed_at,
        "review_note": row.review_note,
        "diffs": [
            {
                **d,
                "old": mask_field_value(d["field"], d["old"]),
                "new": mask_field_value(d["field"], d["new"]),
                "old_display": display_value(d["field"], d["old"]),
                "new_display": display_value(d["field"], d["new"]),
            }
            for d in field_diffs(row)
        ],
    }


def _reviewer_username(names: dict[str, str], reviewed_by: str | None) -> str | None:
    if reviewed_by is None:
        return None
    if reviewed_by == SYSTEM_REVIEWER_ID:
        return "System"
    return names.get(reviewed_by)


def _deleted_voter_times(db: Session, voter_ids: set[str]) -> dict[str, str]:
    """voter_id → deleted_at for soft-/hard-deleted voters (list redaction)."""
    cleaned = {normalize_voter_id(v) for v in voter_ids if v}
    if not cleaned:
        return {}
    rows = db.execute(
        select(Voter.voter_id, Voter.deleted_at).where(
            Voter.voter_id.in_(cleaned),
            Voter.deleted_at.is_not(None),
        )
    ).all()
    return {vid: deleted_at for vid, deleted_at in rows if deleted_at}


def requests_to_public(
    db: Session, rows: list[VoterChangeRequest], *, viewer: User | None = None
) -> list[dict[str, Any]]:
    """Batch-convert rows with a single username lookup and one deleted-voter query."""
    user_ids: set[str] = set()
    voter_ids: set[str] = set()
    for row in rows:
        user_ids.add(row.submitted_by)
        if row.reviewed_by:
            user_ids.add(row.reviewed_by)
        if row.voter_id:
            voter_ids.add(row.voter_id)
    names = _username_map(db, user_ids)
    # Always batch-load deleted times (one query) — managers skip redaction in
    # request_to_public but still avoid N+1 (#73 M2).
    deleted_times = _deleted_voter_times(db, voter_ids)
    return [
        request_to_public(
            db, row, viewer=viewer, usernames=names, deleted_voter_times=deleted_times
        )
        for row in rows
    ]


MAX_LIST_PAGE = 10_000


def list_requests(
    db: Session,
    user: User,
    *,
    status: str | None = None,
    mine_only: bool = False,
    page: int = 1,
    page_size: int = 50,
    ids: list[int] | None = None,
) -> tuple[list[VoterChangeRequest], int]:
    stmt = select(VoterChangeRequest)
    if mine_only or not can_approve_changes(user):
        stmt = stmt.where(VoterChangeRequest.submitted_by == user.id)
    if status:
        if status not in STATUSES:
            raise ServiceError("Unknown status filter", 400, "status")
        stmt = stmt.where(VoterChangeRequest.status == status)
    if ids is not None:
        cleaned = sorted({int(i) for i in ids if int(i) > 0})
        if len(cleaned) > 100:
            raise ServiceError("At most 100 ids may be requested at once", 422, "ids")
        if not cleaned:
            return [], 0
        stmt = stmt.where(VoterChangeRequest.id.in_(cleaned))
    total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    page_size = min(max(1, page_size), 100)
    page_count = max(1, (total + page_size - 1) // page_size) if total else 1
    page = min(max(1, page), page_count, MAX_LIST_PAGE)
    rows = list(
        db.scalars(
            stmt.order_by(VoterChangeRequest.submitted_at.desc(), VoterChangeRequest.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    return rows, total, page


def pending_count(db: Session) -> int:
    return int(
        db.scalar(
            select(func.count()).select_from(VoterChangeRequest).where(
                VoterChangeRequest.status == STATUS_PENDING
            )
        )
        or 0
    )


def _bump_voter_revision_after_decision(db: Session, row: VoterChangeRequest) -> None:
    """Bump the voter's revision (no field change) so sync pull delivers the row (#73 H1).

    Reject/cancel do not alter voter columns; without a revision bump, phones that cleared
    pending markers would never see a pull change and would keep the rejected local values.
    Creates that never applied have no voter row — nothing to bump.

    Only ``revision`` advances — ``updated_at`` stays put so last-write-wins is unchanged (#74).
    """
    if not row.voter_id:
        return
    key = normalize_voter_id(row.voter_id)
    if key.startswith(HASHED_VOTER_ID_PREFIX):
        return
    voter = db.get(Voter, key)
    if voter is None:
        return
    voter.revision = allocate_revision(db)


def reject_request(
    db: Session, request_id: int, user: User, reason: str
) -> VoterChangeRequest:
    if not can_approve_changes(user):
        raise ServiceError(REVIEWER_REQUIRED, 403)
    note = normalize_review_note(reason)
    row = get_request(db, request_id)
    if row.status != STATUS_PENDING:
        raise ServiceError(NOT_PENDING_MESSAGE, 409)
    claimed = db.execute(
        update(VoterChangeRequest)
        .where(
            VoterChangeRequest.id == request_id,
            VoterChangeRequest.status == STATUS_PENDING,
        )
        .values(
            status=STATUS_REJECTED,
            reviewed_by=user.id,
            reviewed_at=_now(),
            review_note=note,
        )
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise ServiceError(ALREADY_REVIEWED_MESSAGE, 409)
    _bump_voter_revision_after_decision(db, row)
    db.commit()
    db.refresh(row)
    return row


def _apply_create(db: Session, row: VoterChangeRequest, source_id: str) -> Voter:
    """Insert a new voter. Hard-deleted rows are reused as a new record; other existing ids
    are rejected as stale upstream before this runs."""
    payload = _decode(row.payload_json)
    data = VoterWrite.model_validate(payload)
    existing = db.get(Voter, data.voter_id)
    if existing is not None and existing.hard_deleted_at is None:
        raise ServiceError(STALE_MESSAGE, 409, "stale")
    now = _now()
    if existing is None:
        voter = Voter(voter_id=data.voter_id, created_at=now, source_id=source_id, revision=0)
        db.add(voter)
    else:
        # Hard-deleted key reuse: same semantics as create_voter (new record, not a restore).
        voter = existing
        voter.created_at = now
        voter.deleted_at = None
        voter.hard_deleted_at = None
    voter.updated_at = now
    voter.source_id = source_id
    apply_write(voter, data)
    voter.revision = allocate_revision(db)
    return voter


def _apply_update(db: Session, row: VoterChangeRequest, source_id: str, reviewer: User) -> Voter:
    voter = get_active(db, row.voter_id or "")
    payload = _decode(row.payload_json)
    # Re-validate through VoterPatch so mobile/party/age rules still apply.
    patch = VoterPatch.model_validate(payload)
    changes = patch.model_dump(exclude_unset=True)
    if "voter_id" in changes:
        ensure_voter_id_unchanged(voter, changes.pop("voter_id"))
    if not can_edit_all_fields(reviewer):
        # Reviewer is manager: same field limits as a direct manager edit.
        blocked = disallowed_changes(voter, changes)
        if blocked:
            raise ServiceError(forbidden_fields_message(blocked), 403, blocked[0])
    for key, value in changes.items():
        setattr(voter, key, value)
    voter.updated_at = _now()
    voter.source_id = source_id
    voter.revision = allocate_revision(db)
    return voter


def _apply_delete(db: Session, row: VoterChangeRequest, source_id: str) -> Voter:
    voter = get_active(db, row.voter_id or "")
    soft_delete_voter(db, voter, source_id, _now())
    return voter


def approve_request(db: Session, request_id: int, user: User, source_id: str) -> VoterChangeRequest:
    if not can_approve_changes(user):
        raise ServiceError(REVIEWER_REQUIRED, 403)
    # Lock the row for this transaction when the dialect supports it (no-op on SQLite).
    row = db.scalars(
        select(VoterChangeRequest)
        .where(VoterChangeRequest.id == request_id)
        .with_for_update()
    ).first()
    if row is None:
        raise ServiceError("Change request not found", 404)

    try:
        payload = _decode(row.payload_json)
    except ServiceError:
        payload = {}
    # Scrubbed rows are cancelled on hard-delete; still answer 410 (not generic 409).
    if is_scrubbed_payload(payload):
        raise ServiceError(SCRUBBED_MESSAGE, 410, "scrubbed")
    if row.status != STATUS_PENDING:
        raise ServiceError(NOT_PENDING_MESSAGE, 409)

    voter: Voter | None = None
    if row.voter_id:
        voter = db.get(Voter, normalize_voter_id(row.voter_id))

    conflicts = stale_conflicts(row, voter)
    if conflicts:
        raise ServiceError(STALE_MESSAGE, 409, "stale")

    try:
        if row.action == ACTION_CREATE:
            _apply_create(db, row, source_id)
        elif row.action == ACTION_UPDATE:
            _apply_update(db, row, source_id, user)
        elif row.action == ACTION_DELETE:
            _apply_delete(db, row, source_id)
        else:
            raise ServiceError("Unknown change action", 500)
        claimed = db.execute(
            update(VoterChangeRequest)
            .where(
                VoterChangeRequest.id == request_id,
                VoterChangeRequest.status == STATUS_PENDING,
            )
            .values(
                status=STATUS_APPROVED,
                reviewed_by=user.id,
                reviewed_at=_now(),
            )
        )
        if claimed.rowcount != 1:
            db.rollback()
            raise ServiceError(ALREADY_REVIEWED_MESSAGE, 409)
        db.commit()
    except ServiceError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise
    db.refresh(row)
    return row


def conflict_payload(row: VoterChangeRequest, voter: Voter | None) -> dict[str, Any]:
    """API/web helper: stale conflicts with mobiles masked in every value field."""
    items = []
    for item in stale_conflicts(row, voter):
        field = item["field"]
        snapshot = mask_field_value(field, item.get("snapshot"))
        current = mask_field_value(field, item.get("current"))
        proposed = mask_field_value(field, item.get("proposed"))
        items.append(
            {
                "field": field,
                "label": item.get("label"),
                "snapshot": snapshot,
                "current": current,
                "proposed": proposed,
                "snapshot_display": display_value(field, item.get("snapshot")),
                "current_display": display_value(field, item.get("current")),
                "proposed_display": display_value(field, item.get("proposed")),
            }
        )
    return {"message": STALE_MESSAGE, "conflicts": items}
