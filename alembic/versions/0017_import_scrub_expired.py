"""Add retention_scrubbed flag and expired status for import batches.

Per-row hard-delete scrubbing must not mark a whole batch scrubbed. Batch-level
retention scrub sets ``retention_scrubbed``. Stale pending/approved batches may
move to ``expired``.

Revision ID: 0017_import_scrub_expired
Revises: 0016_import_column_widths
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0017_import_scrub_expired"
down_revision: Union[str, None] = "0016_import_column_widths"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW_STATUS_CHECK = (
    "status IN ("
    "'pending', 'approved', 'rejected', 'committed', 'rolled_back', "
    "'partially_rolled_back', 'expired')"
)
OLD_STATUS_CHECK = (
    "status IN ("
    "'pending', 'approved', 'rejected', 'committed', 'rolled_back', "
    "'partially_rolled_back')"
)


def upgrade() -> None:
    with op.batch_alter_table(
        "voter_import_batches",
        recreate="always",
    ) as batch:
        batch.add_column(
            sa.Column(
                "retention_scrubbed",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
        batch.drop_constraint("ck_voter_import_batches_status", type_="check")
        batch.create_check_constraint("ck_voter_import_batches_status", NEW_STATUS_CHECK)


def downgrade() -> None:
    conn = op.get_bind()
    expired = conn.execute(
        sa.text("SELECT COUNT(*) FROM voter_import_batches WHERE status = 'expired'")
    ).scalar()
    if expired:
        raise RuntimeError(
            f"Cannot downgrade 0017 while {expired} import batch(es) have status='expired'; "
            "re-status or delete them first"
        )
    with op.batch_alter_table(
        "voter_import_batches",
        recreate="always",
    ) as batch:
        batch.drop_constraint("ck_voter_import_batches_status", type_="check")
        batch.create_check_constraint("ck_voter_import_batches_status", OLD_STATUS_CHECK)
        batch.drop_column("retention_scrubbed")
