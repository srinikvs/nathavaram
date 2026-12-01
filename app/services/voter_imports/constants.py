"""Shared constants and reason codes for staged voter imports."""

from __future__ import annotations

import re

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
STATUS_FAILED = "failed"

ALL_BATCH_STATUSES = frozenset(
    {
        STATUS_PENDING,
        STATUS_APPROVED,
        STATUS_REJECTED,
        STATUS_COMMITTED,
        STATUS_ROLLED_BACK,
        STATUS_PARTIALLY_ROLLED_BACK,
        STATUS_EXPIRED,
        STATUS_FAILED,
    }
)

BATCH_STATUS_MAX_LEN = 32
IMPORT_VOTER_ID_MAX_LEN = 64

CLASS_NEW = "new"
CLASS_MATCHED_CHANGED = "matched_changed"
CLASS_MATCHED_UNCHANGED = "matched_unchanged"
CLASS_DUPLICATE = "duplicate"
CLASS_INVALID = "invalid"
CLASS_MISSING = "missing"
CLASS_DELETED_EXISTING = "deleted_existing"

APPLY_CLASSES = frozenset(
    {CLASS_NEW, CLASS_MATCHED_CHANGED, CLASS_DELETED_EXISTING}
)

ROW_APPROVED = "approved"
ROW_REJECTED = "rejected"
ROW_CONFLICT = "conflict"
ROW_SKIPPED = "skipped"

SCOPE_FIELDS = ("booth", "ward", "village", "panchayath", "mandal", "constituency")
SCOPE_FIELD_MAX_LEN = {
    "booth": 64,
    "ward": 64,
    "village": 128,
    "panchayath": 128,
    "mandal": 128,
    "constituency": 128,
}

# Multipart overhead beyond the CSV/XLSX byte budget (boundaries, headers).
MULTIPART_OVERHEAD = 64 * 1024

# Keyset / IN() chunk size for voter lookups and missing expansion.
IN_CHUNK = 500

REVIEW_NOTE_MAX = 2000

SELF_APPROVE_MESSAGE = "You cannot approve or commit your own import batch"
NOT_PENDING = "Import is not pending review"
NOT_APPROVED = "Import is not approved for commit"
NOT_COMMITTED = "Import is not committed"
SCRUBBED_COMMIT_MESSAGE = "This import was scrubbed and can no longer be committed"
SCRUBBED_ROLLBACK_MESSAGE = "This import was scrubbed and can no longer be rolled back"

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

# User-facing copy for GENERIC_USER_REASON_CODES — no EPIC, no counts.
VOTER_ID_NOT_AVAILABLE = "Voter ID not available"

# Defaults / safety ratios used when settings omit a value.
DEFAULT_SCOPE_MAX_VOTERS = 20_000
DEFAULT_MISSING_INACTIVE_CAP = 500
DEFAULT_MISSING_INACTIVE_DAILY_CAP = 1000
MISSING_INACTIVE_PERCENT_CAP = 0.1
RETENTION_ID_IN_CHUNK = 900

# Module-level retention HMAC key for hashing EPICs in staging (set at app startup).
_IMPORT_HASH_SALT: str | None = None


def configure_import_hash_salt(salt: str) -> None:
    """Install the retention HMAC key used by ``hash_voter_id_for_import`` (call at startup)."""
    global _IMPORT_HASH_SALT
    if not salt or not str(salt).strip():
        raise RuntimeError("Import hash salt is required when imports are enabled")
    _IMPORT_HASH_SALT = str(salt).strip()


def require_import_hash_salt() -> str:
    if not _IMPORT_HASH_SALT:
        raise RuntimeError(
            "Import hash salt is not configured; call configure_import_hash_salt at startup"
        )
    return _IMPORT_HASH_SALT


_HASHED_IMPORT_ID_RE = re.compile(r"^h:[0-9a-f]{32,64}$")


def hash_voter_id_for_import(voter_id: str | None) -> str | None:
    """Full keyed HMAC digest for storage/display (``h:`` + hex; never an EPIC prefix)."""
    if not voter_id:
        return None
    text = str(voter_id)
    # Pass through only well-formed digests — not arbitrary ``h:…`` prefixes.
    if _HASHED_IMPORT_ID_RE.fullmatch(text):
        return text
    from app.services.retention import hash_voter_id_for_retention

    return hash_voter_id_for_retention(text, require_import_hash_salt())


# Stable reason code stored on failed auto-commit batches (never exception args / PII).
AUTO_COMMIT_FAILED = "AUTO_COMMIT_FAILED"


def reason_label(code: str | None, *, detail: str | None = None) -> str:
    """Manager-facing label for a stored reason code."""
    if not code:
        return detail or ""
    # Strip optional field detail suffix from invalid_field:Gender.
    base_code = code.split(":", 1)[0] if code.startswith("invalid_field:") else code
    base = REASON_LABELS.get(base_code, base_code)
    if detail and base_code in {REASON_DUPLICATE, REASON_INVALID_FIELD}:
        return f"{base}: {detail}"
    if code.startswith("invalid_field:") and ":" in code:
        return f"{base}: {code.split(':', 1)[1]}"
    return base

