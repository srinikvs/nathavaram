"""Add import_upload_attempts for per-user import POST rate limits.

Revision ID: 0020_import_upload_attempts
Revises: 0019_import_failed_high_water
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0020_import_upload_attempts"
down_revision: Union[str, None] = "0019_import_failed_high_water"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "import_upload_attempts",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.String(length=36), nullable=False, index=True),
        sa.Column("created_at", sa.String(length=32), nullable=False, index=True),
    )


def downgrade() -> None:
    op.drop_table("import_upload_attempts")
