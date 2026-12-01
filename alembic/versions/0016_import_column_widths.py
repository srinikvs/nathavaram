"""Widen change-request voter_id for retention hashes.

Import tables are created wide in ``0015`` (status String(32), voter_id String(64)).
This revision only widens ``voter_change_requests.voter_id`` from 32 to 64 so retention
``h:`` + 32-hex digests fit. Downgrade aborts (never truncates) if any value exceeds 32.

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


_ALLOWED_LEN_CHECKS = {
    ("voter_change_requests", "voter_id"),
}


def _max_len(conn, table: str, column: str) -> int:
    if (table, column) not in _ALLOWED_LEN_CHECKS:
        raise ValueError(f"Refusing length check on unexpected {table}.{column}")
    # Identifiers are allowlisted above; quote via SQLAlchemy for dialect safety.
    tbl = sa.table(table, sa.column(column))
    value = conn.execute(sa.select(sa.func.max(sa.func.length(tbl.c[column])))).scalar()
    return int(value or 0)


def upgrade() -> None:
    with op.batch_alter_table("voter_change_requests") as batch:
        batch.alter_column(
            "voter_id",
            existing_type=sa.String(length=32),
            type_=sa.String(length=64),
            existing_nullable=True,
        )


def downgrade() -> None:
    conn = op.get_bind()
    longest = _max_len(conn, "voter_change_requests", "voter_id")
    if longest > 32:
        raise RuntimeError(
            f"Cannot downgrade 0016: voter_change_requests.voter_id has value(s) of length "
            f"{longest}, which exceeds String(32). Never truncating."
        )
    with op.batch_alter_table("voter_change_requests") as batch:
        batch.alter_column(
            "voter_id",
            existing_type=sa.String(length=64),
            type_=sa.String(length=32),
            existing_nullable=True,
        )
