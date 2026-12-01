"""Widen import status and retention-hashed voter_id columns.

``partially_rolled_back`` (21) overflowed ``voter_import_batches.status`` String(16).
Retention hashes are ``h:`` + 32 hex (34) and overflowed String(32) on import rows and
change-request ``voter_id``.

Revision ID: 0016_import_column_widths
Revises: 0015_voter_imports
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0016_import_column_widths"
down_revision: Union[str, None] = "0015_voter_imports"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("voter_import_batches") as batch:
        batch.alter_column(
            "status",
            existing_type=sa.String(length=16),
            type_=sa.String(length=32),
            existing_nullable=False,
        )
    with op.batch_alter_table("voter_import_rows") as batch:
        batch.alter_column(
            "voter_id",
            existing_type=sa.String(length=32),
            type_=sa.String(length=64),
            existing_nullable=True,
        )
    with op.batch_alter_table("voter_change_requests") as batch:
        batch.alter_column(
            "voter_id",
            existing_type=sa.String(length=32),
            type_=sa.String(length=64),
            existing_nullable=True,
        )


def downgrade() -> None:
    with op.batch_alter_table("voter_change_requests") as batch:
        batch.alter_column(
            "voter_id",
            existing_type=sa.String(length=64),
            type_=sa.String(length=32),
            existing_nullable=True,
        )
    with op.batch_alter_table("voter_import_rows") as batch:
        batch.alter_column(
            "voter_id",
            existing_type=sa.String(length=64),
            type_=sa.String(length=32),
            existing_nullable=True,
        )
    with op.batch_alter_table("voter_import_batches") as batch:
        batch.alter_column(
            "status",
            existing_type=sa.String(length=32),
            type_=sa.String(length=16),
            existing_nullable=False,
        )
