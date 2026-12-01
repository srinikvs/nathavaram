"""Monotonic server revision used by sync pull."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import SyncState


def allocate_revision(db: Session) -> int:
    return allocate_revisions(db, 1)[0]


def allocate_revisions(db: Session, count: int) -> list[int]:
    """Reserve ``count`` monotonic revisions in one lock/update (SQLite + Postgres)."""
    if count <= 0:
        return []
    dialect = db.get_bind().dialect.name
    stmt = select(SyncState).where(SyncState.id == 1)
    if dialect == "postgresql":
        stmt = stmt.with_for_update()
    state = db.scalar(stmt)
    if state is None:
        raise RuntimeError("sync_state row is missing; run migrations")
    start = state.current_revision
    state.current_revision = start + count
    db.flush()
    return list(range(start + 1, start + count + 1))


def current_revision(db: Session) -> int:
    state = db.get(SyncState, 1)
    if state is None:
        raise RuntimeError("sync_state row is missing; run migrations")
    return state.current_revision
