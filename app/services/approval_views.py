"""Change-request public JSON / display helpers.

Pure extraction from approvals.py (#75 M6) — behaviour unchanged.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.constants import DATA_FIELDS, LABEL_BY_FIELD
from app.errors import ServiceError
from app.models import User, Voter, VoterChangeRequest
from app.permissions import can_approve_voter_changes
from app.services.issues import mask_issue_mobile
from app.services.retention import (
    HARD_DELETE_CANCEL_NOTE,
    REVIEW_CODE_HARD_DELETE_CANCEL,
    SYSTEM_REVIEWER_ID,
    is_scrubbed_payload,
)
from app.services.voters import normalize_voter_id
from app.validation import local_label, parse_dt

ACTION_UPDATE = "update"
ACTION_CREATE = "create"
ACTION_DELETE = "delete"

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_CANCELLED = "cancelled"
STATUSES = frozenset({STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED, STATUS_CANCELLED})

MAX_LIST_PAGE = 10_000


def _decode(raw: str) -> dict[str, Any]:
    import json

    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ServiceError("Corrupt change request payload", 500) from exc
    if not isinstance(value, dict):
        raise ServiceError("Corrupt change request payload", 500)
    return value


def can_approve_changes(user: User) -> bool:
    return can_approve_voter_changes(user)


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


def _reviewer_username(names: dict[str, str], reviewed_by: str | None) -> str | None:
    if reviewed_by is None:
        return None
    if reviewed_by == SYSTEM_REVIEWER_ID:
        return "System"
    return names.get(reviewed_by)


def _review_code_for(row: VoterChangeRequest) -> str | None:
    if row.status == "cancelled" and (row.review_note or "").strip() == HARD_DELETE_CANCEL_NOTE:
        return REVIEW_CODE_HARD_DELETE_CANCEL
    return None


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
    review_code = _review_code_for(row)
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
            "review_code": review_code,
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
        "review_code": review_code,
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


def list_requests(
    db: Session,
    user: User,
    *,
    status: str | None = None,
    mine_only: bool = False,
    page: int = 1,
    page_size: int = 50,
    ids: list[int] | None = None,
) -> tuple[list[VoterChangeRequest], int, int]:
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
            return [], 0, 1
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
