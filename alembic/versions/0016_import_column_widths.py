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


_ALLOWED_LEN_CHECKS = {
    ("voter_change_requests", "voter_id"),
    ("voter_import_rows", "voter_id"),
    ("voter_import_batches", "status"),
}


def _max_len(conn, table: str, column: str) -> int:
    if (table, column) not in _ALLOWED_LEN_CHECKS:
        raise ValueError(f"Refusing length check on unexpected {table}.{column}")
    # Identifiers are allowlisted above; quote via SQLAlchemy for dialect safety.
    tbl = sa.table(table, sa.column(column))
    value = conn.execute(sa.select(sa.func.max(sa.func.length(tbl.c[column])))).scalar()
    return int(value or 0)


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
    conn = op.get_bind()
    checks = (
        ("voter_change_requests", "voter_id", 32),
        ("voter_import_rows", "voter_id", 32),
        ("voter_import_batches", "status", 16),
    )
    for table, column, width in checks:
        longest = _max_len(conn, table, column)
        if longest > width:
            raise RuntimeError(
                f"Cannot downgrade 0016: {table}.{column} has value(s) of length "
                f"{longest}, which exceeds String({width}). Never truncating."
            )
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
