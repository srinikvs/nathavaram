"""Ledger for rolling mark-missing-inactive daily caps.

Additive: ``import_missing_inactive_ledger`` records how many missing voters were
soft-deactivated at commit time, charged to the approver (or auto-committer).
Unique on ``batch_id`` so retries never double-charge. Rollback does not refund.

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
        sa.Column("batch_id", sa.Integer(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.String(length=32), nullable=False, index=True),
        sa.CheckConstraint("count >= 0", name="ck_import_missing_ledger_count"),
        # RESTRICT: keep Manager cap history if the user row is removed.
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_import_missing_ledger_user",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["voter_import_batches.id"],
            name="fk_import_missing_ledger_batch",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("batch_id", name="uq_import_missing_ledger_batch"),
    )


def downgrade() -> None:
    conn = op.get_bind()
    count = conn.execute(sa.text("SELECT COUNT(*) FROM import_missing_inactive_ledger")).scalar()
    if count and int(count) > 0:
        raise RuntimeError(
            "Refusing to drop import_missing_inactive_ledger while rows exist "
            f"({count}). Delete or archive ledger rows first — downgrade is destructive."
        )
    op.drop_table("import_missing_inactive_ledger")
