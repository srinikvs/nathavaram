"""Add voter import staging tables (full/partial import approval).

Additive only: new tables. Existing voters and change requests are untouched.
Staging JSON may hold PII until hard-delete / retention scrub (same as change requests).

Revision ID: 0015_voter_imports
Revises: 0014_voter_change_requests
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0015_voter_imports"
down_revision: Union[str, None] = "0014_voter_change_requests"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TYPE_CHECK = "import_type IN ('full', 'partial')"
STATUS_CHECK = (
    "status IN ("
    "'pending', 'approved', 'rejected', 'committed', 'rolled_back', 'partially_rolled_back'"
    ")"
)
ROW_CLASS_CHECK = (
    "classification IN ("
    "'new', 'matched_changed', 'matched_unchanged', 'duplicate', 'invalid', "
    "'missing', 'deleted_existing'"
    ")"
)
ROW_DECISION_CHECK = (
    "row_decision IS NULL OR row_decision IN ('approved', 'rejected', 'conflict', 'skipped')"
)


def upgrade() -> None:
    op.create_table(
        "voter_import_batches",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("import_type", sa.String(length=16), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("submitted_by", sa.String(length=36), nullable=False),
        sa.Column("submitted_at", sa.String(length=32), nullable=False),
        sa.Column("reviewed_by", sa.String(length=36), nullable=True),
        sa.Column("reviewed_at", sa.String(length=32), nullable=True),
        sa.Column("review_note", sa.Text(), nullable=True),
        sa.Column("committed_at", sa.String(length=32), nullable=True),
        sa.Column("committed_by", sa.String(length=36), nullable=True),
        sa.Column("rolled_back_at", sa.String(length=32), nullable=True),
        sa.Column("rolled_back_by", sa.String(length=36), nullable=True),
        sa.Column("clear_blanks", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("selected_fields_json", sa.Text(), nullable=True),
        sa.Column("mark_missing_inactive", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("restore_deleted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("scope_json", sa.Text(), nullable=True),
        sa.Column("scope_confirmed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("total_rows", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("count_new", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("count_matched_changed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("count_matched_unchanged", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("count_duplicate", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("count_invalid", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("count_missing", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("count_conflict", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("count_deleted_existing", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("rollback_skipped_json", sa.Text(), nullable=True),
        sa.Column("source_id", sa.String(length=64), nullable=True),
        sa.CheckConstraint(TYPE_CHECK, name="ck_voter_import_batches_type"),
        sa.CheckConstraint(STATUS_CHECK, name="ck_voter_import_batches_status"),
    )
    op.create_index("ix_voter_import_batches_status", "voter_import_batches", ["status"])
    op.create_index(
        "ix_voter_import_batches_submitted_by", "voter_import_batches", ["submitted_by"]
    )

    op.create_table(
        "voter_import_rows",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "batch_id",
            sa.Integer(),
            sa.ForeignKey("voter_import_batches.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("row_number", sa.Integer(), nullable=False),
        sa.Column("classification", sa.String(length=32), nullable=False),
        sa.Column("voter_id", sa.String(length=64), nullable=True, index=True),
        sa.Column("invalid_reason", sa.Text(), nullable=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("before_json", sa.Text(), nullable=True),
        sa.Column("diff_json", sa.Text(), nullable=True),
        sa.Column("row_decision", sa.String(length=16), nullable=True),
        sa.Column("before_revision", sa.Integer(), nullable=True),
        sa.Column("applied_revision", sa.Integer(), nullable=True),
        sa.CheckConstraint(ROW_CLASS_CHECK, name="ck_voter_import_rows_classification"),
        sa.CheckConstraint(ROW_DECISION_CHECK, name="ck_voter_import_rows_decision"),
    )
    op.create_index(
        "ix_voter_import_rows_batch_class",
        "voter_import_rows",
        ["batch_id", "classification"],
    )


def downgrade() -> None:
    op.drop_index("ix_voter_import_rows_batch_class", table_name="voter_import_rows")
    op.drop_table("voter_import_rows")
    op.drop_index("ix_voter_import_batches_submitted_by", table_name="voter_import_batches")
    op.drop_index("ix_voter_import_batches_status", table_name="voter_import_batches")
    op.drop_table("voter_import_batches")
