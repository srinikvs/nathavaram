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
