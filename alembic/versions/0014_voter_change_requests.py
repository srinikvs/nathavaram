"""Add voter_change_requests for the user-edit approval workflow.

Additive only: new table. Existing voters, users, and sync rows are untouched.
One pending request per voter_id is enforced by a partial unique index.

Revision ID: 0014_voter_change_requests
Revises: 0013_campaign_idempotency
Create Date: 2026-11-30
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0014_voter_change_requests"
down_revision: Union[str, None] = "0013_campaign_idempotency"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACTION_CHECK = "action IN ('update', 'create', 'delete')"
STATUS_CHECK = "status IN ('pending', 'approved', 'rejected', 'cancelled')"


def upgrade() -> None:
    op.create_table(
        "voter_change_requests",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("voter_id", sa.String(length=32), nullable=True),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("snapshot_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("submitted_by", sa.String(length=36), nullable=False),
        sa.Column("submitted_at", sa.String(length=32), nullable=False),
        sa.Column("reviewed_by", sa.String(length=36), nullable=True),
        sa.Column("reviewed_at", sa.String(length=32), nullable=True),
        sa.Column("review_note", sa.Text(), nullable=True),
        sa.CheckConstraint(ACTION_CHECK, name="ck_voter_change_requests_action"),
        sa.CheckConstraint(STATUS_CHECK, name="ck_voter_change_requests_status"),
    )
    op.create_index(
        "ix_voter_change_requests_voter_id", "voter_change_requests", ["voter_id"]
    )
    op.create_index(
        "ix_voter_change_requests_status", "voter_change_requests", ["status"]
    )
    op.create_index(
        "ix_voter_change_requests_submitted_by",
        "voter_change_requests",
        ["submitted_by"],
    )
    # At most one pending request per voter_id. Creates store the proposed voter_id here.
    # SQLite and PostgreSQL both support partial unique indexes.
    op.create_index(
        "uq_voter_change_requests_pending_voter",
        "voter_change_requests",
        ["voter_id"],
        unique=True,
        sqlite_where=sa.text("status = 'pending' AND voter_id IS NOT NULL"),
        postgresql_where=sa.text("status = 'pending' AND voter_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_voter_change_requests_pending_voter",
        table_name="voter_change_requests",
    )
    op.drop_index(
        "ix_voter_change_requests_submitted_by",
        table_name="voter_change_requests",
    )
    op.drop_index("ix_voter_change_requests_status", table_name="voter_change_requests")
    op.drop_index("ix_voter_change_requests_voter_id", table_name="voter_change_requests")
    op.drop_table("voter_change_requests")
