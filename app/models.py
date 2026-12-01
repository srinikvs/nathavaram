"""ORM models. See docs/SCHEMA.md for the column contract."""

from __future__ import annotations

import uuid

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.issue_rules import ISSUE_STATUSES, NOTE_KIND, SYSTEM_KIND


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('admin', 'manager', 'user')", name="ck_users_role"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    username: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)
    must_change_password: Mapped[bool] = mapped_column(
        nullable=False, default=True, server_default=true()
    )
    is_owner: Mapped[bool] = mapped_column(nullable=False, default=False, server_default=false())
    token_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    deleted_at: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)


class SyncState(Base):
    """Single-row counter. Every voter mutation takes the next revision."""

    __tablename__ = "sync_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    current_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Monotonic high-water for sync pull cursors (never moves backwards).
    pull_high_water: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Voter(Base):
    """One row per voter. voter_id (EPIC number) is the primary key.

    Soft delete sets deleted_at and keeps every field (restorable). Hard delete strips the
    personal fields, sets hard_deleted_at and keeps the row so sync can propagate the wipe.
    The same voter_id can be added again: that revives the row in place.

    ``revision`` advances on every mutation sync must deliver — including reject/cancel of a
    pending change, which bumps revision with **no** field change and leaves ``updated_at``
    unchanged. ``updated_at`` is the last field-level write time (last-write-wins on sync).
    """

    __tablename__ = "voters"
    __table_args__ = (
        CheckConstraint("age IS NULL OR (age >= 1 AND age <= 130)", name="ck_voters_age"),
        CheckConstraint(
            "party IS NULL OR party IN ("
            "'TDP', 'YSRCP', 'Jana Sena', 'BJP', 'INC', 'CPI', "
            "'Independent', 'Unknown', 'Prefer not to say'"
            ")",
            name="ck_voters_party",
        ),
        CheckConstraint(
            "gender IS NULL OR gender IN ('Male', 'Female', 'Other')",
            name="ck_voters_gender",
        ),
    )

    voter_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    booth: Mapped[str | None] = mapped_column(String(64), index=True)
    booth_s_no: Mapped[str | None] = mapped_column(String(64))
    ward: Mapped[str | None] = mapped_column(String(64), index=True)
    ward_s_no: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str] = mapped_column(String(128), nullable=False)
    last_name: Mapped[str | None] = mapped_column(String(128))
    relative_name: Mapped[str | None] = mapped_column(String(128))
    house_no: Mapped[str | None] = mapped_column(String(64))
    gender: Mapped[str | None] = mapped_column(String(16))
    age: Mapped[int | None] = mapped_column(Integer)
    street: Mapped[str | None] = mapped_column(Text)
    mobile: Mapped[str | None] = mapped_column(String(20))
    caste: Mapped[str | None] = mapped_column(String(128))
    village: Mapped[str | None] = mapped_column(String(128))
    panchayath: Mapped[str | None] = mapped_column(String(128))
    mandal: Mapped[str | None] = mapped_column(String(128))
    current_city: Mapped[str | None] = mapped_column(String(128))
    # New inserts default to Local (Python-side). server_default stays false() so rows that
    # existed before the column was added keep migrating as Non-Local; no backfill.
    is_local: Mapped[bool] = mapped_column(nullable=False, default=True, server_default=false())
    party: Mapped[str | None] = mapped_column(String(32))
    constituency: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    deleted_at: Mapped[str | None] = mapped_column(String(32))
    # Set only by hard delete. A row with hard_deleted_at can never be restored.
    hard_deleted_at: Mapped[str | None] = mapped_column(String(32))
    source_id: Mapped[str | None] = mapped_column(String(64))


_STATUS_SQL = ", ".join(f"'{status}'" for status in ISSUE_STATUSES)


class PublicIssue(Base):
    """One public issue. voter_id is a snapshot: it is set only when it matched an active voter.

    Name and mobile are copied at creation and never follow later voter edits.
    """

    __tablename__ = "public_issues"
    __table_args__ = (
        CheckConstraint(f"status IN ({_STATUS_SQL})", name="ck_public_issues_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    voter_id: Mapped[str | None] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    mobile: Mapped[str] = mapped_column(String(20), nullable=False)
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    issue: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False)


class PublicIssueStatusEvent(Base):
    """Append-only status history. from_status is NULL only for the first (creation) row."""

    __tablename__ = "public_issue_status_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    issue_id: Mapped[int] = mapped_column(
        ForeignKey("public_issues.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str] = mapped_column(String(16), nullable=False)
    changed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    changed_at: Mapped[str] = mapped_column(String(32), nullable=False)


class PublicIssuePhoto(Base):
    """Metadata for one stored photo. The file lives outside static/ under the photo directory."""

    __tablename__ = "public_issue_photos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    issue_id: Mapped[int] = mapped_column(
        ForeignKey("public_issues.id", ondelete="CASCADE"), nullable=False, index=True
    )
    storage_name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    uploaded_by: Mapped[str] = mapped_column(String(64), nullable=False)
    uploaded_at: Mapped[str] = mapped_column(String(32), nullable=False)


class PublicIssueNote(Base):
    """Notes thread. kind 'note' is written by a user and is never edited; 'system' records a
    status change. Only an admin may delete a 'note' row."""

    __tablename__ = "public_issue_notes"
    __table_args__ = (
        CheckConstraint(
            f"kind IN ('{NOTE_KIND}', '{SYSTEM_KIND}')", name="ck_public_issue_notes_kind"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    issue_id: Mapped[int] = mapped_column(
        ForeignKey("public_issues.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    author: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)


_CHANNEL_SQL = "'sms', 'whatsapp'"
_TARGET_SQL = "'ward', 'booth', 'panchayath', 'mandal', 'constituency'"
_SEND_MODE_SQL = "'now', 'daily'"
_CAMPAIGN_STATUS_SQL = "'queued', 'sending', 'scheduled', 'paused', 'completed', 'cancelled'"
_RECIPIENT_STATUS_SQL = "'initiated', 'processed', 'sent', 'rejected'"


class Campaign(Base):
    """One SMS or WhatsApp campaign. target_values_json is a JSON list of selected geo values."""

    __tablename__ = "campaigns"
    __table_args__ = (
        CheckConstraint(f"channel IN ({_CHANNEL_SQL})", name="ck_campaigns_channel"),
        CheckConstraint(f"target_type IN ({_TARGET_SQL})", name="ck_campaigns_target_type"),
        CheckConstraint(f"send_mode IN ({_SEND_MODE_SQL})", name="ck_campaigns_send_mode"),
        CheckConstraint(f"status IN ({_CAMPAIGN_STATUS_SQL})", name="ck_campaigns_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    target_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_values_json: Mapped[str] = mapped_column(Text, nullable=False)
    send_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    daily_times_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    start_date: Mapped[str | None] = mapped_column(String(10))
    end_date: Mapped[str | None] = mapped_column(String(10))
    schedule_active: Mapped[bool] = mapped_column(nullable=False, default=True, server_default=true())
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    provider_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="dry_run")
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)
    cancelled_at: Mapped[str | None] = mapped_column(String(32))


class CampaignPhoto(Base):
    """Metadata for one campaign photo. Files live under the campaign photo directory."""

    __tablename__ = "campaign_photos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False, index=True
    )
    storage_name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    uploaded_by: Mapped[str] = mapped_column(String(64), nullable=False)
    uploaded_at: Mapped[str] = mapped_column(String(32), nullable=False)


class CampaignRecipient(Base):
    """One voter targeted by a campaign. mobile stores a masked display value only."""

    __tablename__ = "campaign_recipients"
    __table_args__ = (
        CheckConstraint(
            f"status IN ({_RECIPIENT_STATUS_SQL})", name="ck_campaign_recipients_status"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False, index=True
    )
    voter_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    mobile: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)


class CampaignDelivery(Base):
    """One delivery attempt for a recipient in a run slot. Unique per campaign/slot/recipient."""

    __tablename__ = "campaign_deliveries"
    __table_args__ = (
        CheckConstraint(
            f"status IN ({_RECIPIENT_STATUS_SQL})", name="ck_campaign_deliveries_status"
        ),
        UniqueConstraint(
            "campaign_id", "recipient_id", "slot_key", name="uq_campaign_delivery_slot"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False, index=True
    )
    recipient_id: Mapped[int] = mapped_column(
        ForeignKey("campaign_recipients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # IST calendar date + HH:MM for scheduled slots; "now" for immediate sends.
    slot_key: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_ref: Mapped[str | None] = mapped_column(String(128))
    detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(32), nullable=False)


class CampaignScheduleRun(Base):
    """Claimed daily IST slot. Prevents double-sending the same campaign time on the same day."""

    __tablename__ = "campaign_schedule_runs"
    __table_args__ = (
        UniqueConstraint(
            "campaign_id", "run_date", "run_time", name="uq_campaign_schedule_run_slot"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False, index=True
    )
    run_date: Mapped[str] = mapped_column(String(10), nullable=False)  # YYYY-MM-DD IST
    run_time: Mapped[str] = mapped_column(String(5), nullable=False)  # HH:MM
    claimed_at: Mapped[str] = mapped_column(String(32), nullable=False)
    completed_at: Mapped[str | None] = mapped_column(String(32))
    recipient_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class CampaignIdempotencyKey(Base):
    """Maps an Idempotency-Key header to a campaign so create retries return the same row."""

    __tablename__ = "campaign_idempotency_keys"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "channel", "idem_key", name="uq_campaign_idempotency_user_channel_key"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    idem_key: Mapped[str] = mapped_column(String(128), nullable=False)
    campaign_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[str] = mapped_column(String(32), nullable=False)


_CHANGE_ACTION_SQL = "'update', 'create', 'delete'"
_CHANGE_STATUS_SQL = "'pending', 'approved', 'rejected', 'cancelled'"


class VoterChangeRequest(Base):
    """A proposed voter create/update/delete waiting for manager or admin review.

    Regular users never write the voters table directly: their edits land here first.
    Status moves to approved / rejected / cancelled; rows are kept for audit. Payload PII
    is scrubbed after hard-delete or after the retention window on decided requests.
    """

    __tablename__ = "voter_change_requests"
    __table_args__ = (
        CheckConstraint(
            f"action IN ({_CHANGE_ACTION_SQL})", name="ck_voter_change_requests_action"
        ),
        CheckConstraint(
            f"status IN ({_CHANGE_STATUS_SQL})", name="ck_voter_change_requests_status"
        ),
        # Mirrors migration 0014: at most one pending request per voter_id.
        Index(
            "uq_voter_change_requests_pending_voter",
            "voter_id",
            unique=True,
            sqlite_where=text("status = 'pending' AND voter_id IS NOT NULL"),
            postgresql_where=text("status = 'pending' AND voter_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Proposed or existing VoterId. Null only if a create somehow lacks one (not used in practice).
    # 64: retention may replace EPIC with "h:" + 32-hex HMAC digest.
    voter_id: Mapped[str | None] = mapped_column(String(64), index=True)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    snapshot_json: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    submitted_by: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    submitted_at: Mapped[str] = mapped_column(String(32), nullable=False)
    reviewed_by: Mapped[str | None] = mapped_column(String(36))
    reviewed_at: Mapped[str | None] = mapped_column(String(32))
    review_note: Mapped[str | None] = mapped_column(Text)


_IMPORT_TYPE_SQL = "'full', 'partial'"
_IMPORT_STATUS_SQL = (
    "'pending', 'approved', 'rejected', 'committed', 'rolled_back', "
    "'partially_rolled_back', 'expired', 'failed'"
)
_IMPORT_CLASS_SQL = (
    "'new', 'matched_changed', 'matched_unchanged', 'duplicate', 'invalid', "
    "'missing', 'deleted_existing'"
)


class VoterImportBatch(Base):
    """Staged Full/Partial voter import awaiting Manager/Admin review.

    Production ``voters`` rows change only on commit (one transaction). Rollback restores
    only fields this batch changed and is Super Admin (admin) only. Staging JSON may hold
    PII until hard-delete / retention scrub.
    """

    __tablename__ = "voter_import_batches"
    __table_args__ = (
        CheckConstraint(
            f"import_type IN ({_IMPORT_TYPE_SQL})", name="ck_voter_import_batches_type"
        ),
        CheckConstraint(
            f"status IN ({_IMPORT_STATUS_SQL})", name="ck_voter_import_batches_status"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    import_type: Mapped[str] = mapped_column(String(16), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    # 32: fits partially_rolled_back (21) and future status labels.
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    submitted_by: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    submitted_at: Mapped[str] = mapped_column(String(32), nullable=False)
    reviewed_by: Mapped[str | None] = mapped_column(String(36))
    reviewed_at: Mapped[str | None] = mapped_column(String(32))
    review_note: Mapped[str | None] = mapped_column(Text)
    committed_at: Mapped[str | None] = mapped_column(String(32))
    committed_by: Mapped[str | None] = mapped_column(String(36))
    rolled_back_at: Mapped[str | None] = mapped_column(String(32))
    rolled_back_by: Mapped[str | None] = mapped_column(String(36))
    clear_blanks: Mapped[bool] = mapped_column(nullable=False, default=False, server_default=false())
    selected_fields_json: Mapped[str | None] = mapped_column(Text)
    mark_missing_inactive: Mapped[bool] = mapped_column(
        nullable=False, default=False, server_default=false()
    )
    restore_deleted: Mapped[bool] = mapped_column(
        nullable=False, default=False, server_default=false()
    )
    scope_json: Mapped[str | None] = mapped_column(Text)
    scope_confirmed: Mapped[bool] = mapped_column(
        nullable=False, default=False, server_default=false()
    )
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    count_new: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    count_matched_changed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    count_matched_unchanged: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    count_duplicate: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    count_invalid: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    count_missing: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    count_conflict: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    count_deleted_existing: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rollback_skipped_json: Mapped[str | None] = mapped_column(Text)
    source_id: Mapped[str | None] = mapped_column(String(64))
    # SHA-256 of upload bytes — auto-commit failure idempotency / duplicate detection.
    payload_sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    # True only after a batch-level retention scrub (not per-row hard-delete scrubbing).
    retention_scrubbed: Mapped[bool] = mapped_column(
        nullable=False, default=False, server_default=false()
    )


class VoterImportRow(Base):
    """One classified row inside a staged import batch.

    ``payload_json`` holds only fields this row will apply (never a full stale snapshot for
    updates). ``before_revision`` / ``applied_revision`` support optimistic concurrency.
    """

    __tablename__ = "voter_import_rows"
    __table_args__ = (
        CheckConstraint(
            f"classification IN ({_IMPORT_CLASS_SQL})",
            name="ck_voter_import_rows_classification",
        ),
        CheckConstraint(
            "row_decision IS NULL OR row_decision IN "
            "('approved', 'rejected', 'conflict', 'skipped')",
            name="ck_voter_import_rows_decision",
        ),
        Index("ix_voter_import_rows_batch_class", "batch_id", "classification"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("voter_import_batches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    classification: Mapped[str] = mapped_column(String(32), nullable=False)
    # 64: retention may replace EPIC with "h:" + 32-hex HMAC digest.
    voter_id: Mapped[str | None] = mapped_column(String(64), index=True)
    invalid_reason: Mapped[str | None] = mapped_column(Text)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    before_json: Mapped[str | None] = mapped_column(Text)
    diff_json: Mapped[str | None] = mapped_column(Text)
    row_decision: Mapped[str | None] = mapped_column(String(16))
    before_revision: Mapped[int | None] = mapped_column(Integer)
    applied_revision: Mapped[int | None] = mapped_column(Integer)


class ImportMissingInactiveLedger(Base):
    """Authoritative count of missing voters soft-deactivated at commit (Manager daily cap).

    Charged to the approver (``user_id``); unique on ``batch_id`` so retries never
    double-charge. Rollback does not refund.
    """

    __tablename__ = "import_missing_inactive_ledger"
    __table_args__ = (
        UniqueConstraint("batch_id", name="uq_import_missing_ledger_batch"),
        CheckConstraint("count >= 0", name="ck_import_missing_ledger_count"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    batch_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("voter_import_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, index=True)


class ImportUploadAttempt(Base):
    """Per-user import POST attempt for rolling-minute rate limits (includes rejects)."""

    __tablename__ = "import_upload_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    created_at: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
