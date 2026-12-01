"""Shared constants for staged voter imports."""

from __future__ import annotations

TYPE_FULL = "full"
TYPE_PARTIAL = "partial"
TYPES = frozenset({TYPE_FULL, TYPE_PARTIAL})

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_COMMITTED = "committed"
STATUS_ROLLED_BACK = "rolled_back"
STATUS_PARTIALLY_ROLLED_BACK = "partially_rolled_back"
STATUS_EXPIRED = "expired"

CLASS_NEW = "new"
CLASS_MATCHED_CHANGED = "matched_changed"
CLASS_MATCHED_UNCHANGED = "matched_unchanged"
CLASS_DUPLICATE = "duplicate"
CLASS_INVALID = "invalid"
CLASS_MISSING = "missing"
CLASS_DELETED_EXISTING = "deleted_existing"

ROW_APPROVED = "approved"
ROW_REJECTED = "rejected"
ROW_CONFLICT = "conflict"
ROW_SKIPPED = "skipped"

SCOPE_FIELDS = ("village", "booth", "ward", "panchayath", "mandal", "constituency")
# Per-field max lengths aligned with voters.* column widths.
SCOPE_FIELD_MAX_LEN = {
    "village": 128,
    "booth": 64,
    "ward": 64,
    "panchayath": 128,
    "mandal": 128,
    "constituency": 128,
}
APPLY_CLASSES = frozenset({CLASS_NEW, CLASS_MATCHED_CHANGED, CLASS_DELETED_EXISTING})
REVIEW_NOTE_MAX = 2000
SELF_APPROVE_MESSAGE = "You cannot approve or commit your own import batch"
NOT_PENDING = "Only a pending import can be reviewed"
NOT_APPROVED = "Only an approved import can be committed"
NOT_COMMITTED = "Only a committed import can be rolled back"
SCRUBBED_ROLLBACK_MESSAGE = (
    "This import batch was scrubbed by retention and cannot be rolled back"
)
SCRUBBED_COMMIT_MESSAGE = (
    "This import batch was scrubbed by retention and cannot be committed"
)
IN_CHUNK = 900
MULTIPART_OVERHEAD = 512 * 1024  # allowance for multipart boundaries + form fields
ALL_BATCH_STATUSES = (
    STATUS_PENDING,
    STATUS_APPROVED,
    STATUS_REJECTED,
    STATUS_COMMITTED,
    STATUS_ROLLED_BACK,
    STATUS_PARTIALLY_ROLLED_BACK,
    STATUS_EXPIRED,
)
BATCH_STATUS_MAX_LEN = 32
IMPORT_VOTER_ID_MAX_LEN = 64
VOTER_DELETED_REASON = "voter_deleted"
# Shown to roles below Manager for not-found / soft-deleted / hard-deleted IDs.
VOTER_ID_NOT_AVAILABLE = "Voter ID not available"
# Minimal before_json keys for deleted_existing (CAS restore; live fields loaded at commit).
DELETED_BEFORE_KEYS = ("voter_id", "revision")

# Stored reason codes (no raw EPICs). Managers see labels; users get a generic message
# for the sensitive subset.
REASON_NOT_FOUND = "not_found"
REASON_SOFT_DELETED = "soft_deleted"
REASON_HARD_DELETED = "hard_deleted"
REASON_UNRESTORABLE = "unrestorable"
REASON_DUPLICATE = "duplicate"
REASON_VOTER_REQUIRED = "voter_required"
REASON_VOTER_INVALID = "voter_invalid"
REASON_INVALID_FIELD = "invalid_field"
REASON_VALIDATION = "validation_failed"
REASON_MISSING_FROM_SCOPE = "missing_from_scope"
REASON_VOTER_DELETED = "voter_deleted"
REASON_VOTER_GONE = "voter_gone"
REASON_EDITED_AFTER_COMMIT = "edited_after_commit"
REASON_SOFT_DELETE_RACE = "soft_delete_race"
REASON_ALREADY_ACTIVE = "already_active"
REASON_REVISION_RACE = "revision_race"
REASON_RESTORE_NOT_OPTED = "restore_not_opted_in"
REASON_MISSING_INACTIVE_SKIPPED = "missing_inactive_skipped"
REASON_MISSING_OR_INACTIVE = "missing_or_inactive"
REASON_CHANGED_SINCE_STAGING = "changed_since_staging"
REASON_ALREADY_EXISTS = "already_exists"
REASON_ALREADY_EXISTS_DELETED = "already_exists_deleted"
REASON_EXPECTED_SOFT_DELETED = "expected_soft_deleted"

REASON_LABELS: dict[str, str] = {
    REASON_NOT_FOUND: "VoterId not found for partial update",
    REASON_SOFT_DELETED: "Soft-deleted voter; restore requires approver opt-in",
    REASON_HARD_DELETED: "Permanently deleted record; cannot re-import",
    REASON_UNRESTORABLE: "Deleted record whose details were removed; cannot restore",
    REASON_DUPLICATE: "Duplicate VoterId earlier in this file",
    REASON_VOTER_REQUIRED: "VoterId is required",
    REASON_VOTER_INVALID: "VoterId is invalid",
    REASON_INVALID_FIELD: "Invalid field value",
    REASON_VALIDATION: "Validation failed",
    REASON_MISSING_FROM_SCOPE: "Present in confirmed scope but missing from import file",
    REASON_VOTER_DELETED: "Voter hard-deleted after staging",
    REASON_VOTER_GONE: "Voter gone at rollback",
    REASON_EDITED_AFTER_COMMIT: "Voter edited after commit",
    REASON_SOFT_DELETE_RACE: "Soft-delete race after restore",
    REASON_ALREADY_ACTIVE: "Already active",
    REASON_REVISION_RACE: "Revision race",
    REASON_RESTORE_NOT_OPTED: "Restore-deleted not opted in",
    REASON_MISSING_INACTIVE_SKIPPED: "Missing-inactive skipped: scope not confirmed",
    REASON_MISSING_OR_INACTIVE: "Voter missing or already inactive at commit",
    REASON_CHANGED_SINCE_STAGING: "Voter changed since staging; re-stage or review",
    REASON_ALREADY_EXISTS: "VoterId already exists at commit",
    REASON_ALREADY_EXISTS_DELETED: "VoterId already exists (deleted); re-stage as restore",
    REASON_EXPECTED_SOFT_DELETED: "Expected soft-deleted voter at commit",
}

# Codes that look like get_active() 404 to roles below Manager.
GENERIC_USER_REASON_CODES = frozenset(
    {
        REASON_NOT_FOUND,
        REASON_SOFT_DELETED,
        REASON_HARD_DELETED,
        REASON_UNRESTORABLE,
    }
)


def truncate_voter_id(voter_id: str | None) -> str | None:
    """Short opaque id for storage/display (no full EPIC)."""
    if not voter_id:
        return None
    text = str(voter_id)
    if text.startswith("h:"):
        return text
    if len(text) <= 8:
        return text
    return f"{text[:3]}…{text[-3:]}"


def reason_label(code: str | None, *, detail: str | None = None) -> str:
    """Manager-facing label for a stored reason code."""
    if not code:
        return detail or ""
    base = REASON_LABELS.get(code, code)
    if detail and code in {REASON_DUPLICATE, REASON_INVALID_FIELD}:
        return f"{base}: {detail}"
    return base
