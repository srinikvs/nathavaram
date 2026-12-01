"""Ledger for rolling mark-missing-inactive daily caps.

Additive: ``import_missing_inactive_ledger`` records how many missing voters a Manager
actually soft-deactivated at commit time (authoritative for the 24h cap).

Revision ID: 0018_import_missing_cap_ledger
Revises: 0017_import_scrub_expired
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0018_import_missing_cap_ledger"
down_revision: Union[str, None] = "0017_import_scrub_expired"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "import_missing_inactive_ledger",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.String(length=36), nullable=False, index=True),
        sa.Column("batch_id", sa.Integer(), nullable=False, index=True),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.String(length=32), nullable=False, index=True),
        sa.UniqueConstraint("batch_id", name="uq_import_missing_ledger_batch"),
    )


def downgrade() -> None:
    op.drop_table("import_missing_inactive_ledger")
