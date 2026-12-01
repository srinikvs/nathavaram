"""Monotonic server revision used by sync pull."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import SyncState, Voter


def allocate_revision(db: Session) -> int:
    return allocate_revisions(db, 1)[0]


def allocate_revisions(db: Session, count: int) -> list[int]:
    """Reserve ``count`` monotonic revisions in one lock/update (SQLite + Postgres).

    Callers that write voters must keep this bump in the **same transaction** as those
    writes so pull never observes a cursor past uncommitted revisions.
    """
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


def pull_high_water_revision(db: Session) -> int:
    """Revision safe for sync clients to store as a cursor.

    Read-only: never writes or flushes (safe on GET ``pull_changes``). Returns the
    monotonic high-water ``max(stored, min(current_revision, max(Voter.revision)))``.
    Persist advances via ``advance_pull_high_water`` on write paths.
    """
    state = db.get(SyncState, 1)
    if state is None:
        raise RuntimeError("sync_state row is missing; run migrations")
    max_voter = int(db.scalar(select(func.max(Voter.revision))) or 0)
    candidate = min(int(state.current_revision), max_voter)
    stored = int(getattr(state, "pull_high_water", 0) or 0)
    return max(stored, candidate)


def advance_pull_high_water(db: Session) -> int:
    """Persist a monotonic pull high-water after voter writes (not on GET pull)."""
    dialect = db.get_bind().dialect.name
    stmt = select(SyncState).where(SyncState.id == 1)
    if dialect == "postgresql":
        stmt = stmt.with_for_update()
    state = db.scalar(stmt)
    if state is None:
        raise RuntimeError("sync_state row is missing; run migrations")
    max_voter = int(db.scalar(select(func.max(Voter.revision))) or 0)
    candidate = min(int(state.current_revision), max_voter)
    stored = int(getattr(state, "pull_high_water", 0) or 0)
    if candidate > stored:
        state.pull_high_water = candidate
        db.flush()
        return candidate
    return stored
