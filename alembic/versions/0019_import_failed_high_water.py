"""Add import failed status, payload_sha256, and sync pull_high_water.

Revision ID: 0019_import_failed_high_water
Revises: 0018_import_missing_cap_ledger
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0019_import_failed_high_water"
down_revision: Union[str, None] = "0018_import_missing_cap_ledger"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW_STATUS_CHECK = (
    "status IN ('pending', 'approved', 'rejected', 'committed', 'rolled_back', "
    "'partially_rolled_back', 'expired', 'failed')"
)
OLD_STATUS_CHECK = (
    "status IN ('pending', 'approved', 'rejected', 'committed', 'rolled_back', "
    "'partially_rolled_back', 'expired')"
)


def upgrade() -> None:
    with op.batch_alter_table("voter_import_batches") as batch:
        batch.drop_constraint("ck_voter_import_batches_status", type_="check")
        batch.create_check_constraint("ck_voter_import_batches_status", NEW_STATUS_CHECK)
        batch.add_column(sa.Column("payload_sha256", sa.String(length=64), nullable=True))
        batch.create_index("ix_voter_import_batches_payload_sha256", ["payload_sha256"])

    with op.batch_alter_table("sync_state") as batch:
        batch.add_column(
            sa.Column("pull_high_water", sa.Integer(), nullable=False, server_default="0")
        )


def downgrade() -> None:
    conn = op.get_bind()
    failed = conn.execute(
        sa.text("SELECT COUNT(*) FROM voter_import_batches WHERE status = 'failed'")
    ).scalar()
    if failed and int(failed) > 0:
        raise RuntimeError(
            f"Cannot downgrade 0019 while {failed} import batch(es) have status='failed'"
        )
    with op.batch_alter_table("voter_import_batches") as batch:
        batch.drop_index("ix_voter_import_batches_payload_sha256")
        batch.drop_column("payload_sha256")
        batch.drop_constraint("ck_voter_import_batches_status", type_="check")
        batch.create_check_constraint("ck_voter_import_batches_status", OLD_STATUS_CHECK)

    with op.batch_alter_table("sync_state") as batch:
        batch.drop_column("pull_high_water")
