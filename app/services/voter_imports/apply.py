"""Commit / apply staged import rows to production voters.

Revisions are reserved with ``allocate_revisions_for_apply`` in the **same transaction**
as the voter writes. ``pull_changes`` also caps ``server_revision`` at
``max(Voter.revision)`` so a client cursor cannot skip updates.

Mark-missing daily ledger is charged to the approver who enabled mark-missing
(``reviewed_by``), falling back to the committer on auto-commit. Unique on
``batch_id`` — retries do not double-charge. Voter rollback does **not** refund.
If commit CAS/apply fails after a SQLite early ledger insert, the reservation is
reversed so SQLite matches PostgreSQL (same-txn) behaviour.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import load_settings
from app.constants import DATA_FIELDS
from app.errors import ServiceError
from app.models import ImportMissingInactiveLedger, User, Voter, VoterImportBatch, VoterImportRow
from app.permissions import is_admin
from app.services.revision import advance_pull_high_water
from app.services.voters import is_unrecoverable_soft_delete, normalize_voter_id
from app.services.voter_imports.constants import (
    APPLY_CLASSES,
    CLASS_DELETED_EXISTING,
    CLASS_MISSING,
    CLASS_NEW,
    DEFAULT_MISSING_INACTIVE_DAILY_CAP,
    NOT_APPROVED,
    REASON_ALREADY_EXISTS,
    REASON_ALREADY_EXISTS_DELETED,
    REASON_CHANGED_SINCE_STAGING,
    REASON_EXPECTED_SOFT_DELETED,
    REASON_HARD_DELETED,
    REASON_MISSING_INACTIVE_SKIPPED,
    REASON_MISSING_OR_INACTIVE,
    REASON_RESTORE_NOT_OPTED,
    REASON_UNRESTORABLE,
    REASON_VOTER_REQUIRED,
    ROW_APPROVED,
    ROW_CONFLICT,
    ROW_SKIPPED,
    SCRUBBED_COMMIT_MESSAGE,
    STATUS_APPROVED,
    STATUS_COMMITTED,
)
from app.services.voter_imports.queries import ensure_can_review, get_batch
from app.services.voter_imports.util import (
    allocate_revisions_for_apply,
    audit,
    decode_json,
    encode,
    is_scrubbed_batch,
    load_voters_by_ids,
    now,
)
from app.services.voter_imports.writes import cas_update_voter, create_voter_from_payload
from app.validation import dump_dt

# Bounded retries when SQLite reports a lock during commit / cap reservation.
_COMMIT_LOCK_RETRIES = 5
_COMMIT_LOCK_SLEEP_SEC = 0.05


def _planned_missing_inactive(rows: list[VoterImportRow], batch: VoterImportBatch) -> int:
    if not batch.mark_missing_inactive:
        return 0
    return sum(
        1
        for row in rows
        if row.row_decision == ROW_APPROVED and row.classification == CLASS_MISSING and row.voter_id
    )


def _next_revision(rev_iter: Iterator[int]) -> int:
    try:
        return next(rev_iter)
    except StopIteration as exc:
        raise ServiceError(
            "Import revision pool exhausted; re-stage or retry the commit",
            500,
            "revision",
        ) from exc


def release_missing_daily_cap_reservation(db: Session, batch_id: int) -> None:
    """Undo a ledger reservation **created in this call** (SQLite early-commit path).

    Never call this for a ledger row that already existed before the call — that would
    refund a prior successful commit. PostgreSQL reserves in the caller's transaction,
    so ``db.rollback()`` already clears an uncommitted insert; this delete is then a
    no-op. Safe to call after a session rollback.
    """
    db.execute(
        delete(ImportMissingInactiveLedger).where(
            ImportMissingInactiveLedger.batch_id == batch_id
        )
    )
    db.commit()


def _reserve_ledger_in_session(
    session: Session,
    *,
    batch_id: int,
    charge_user: User,
    actor: User,
    planned: int,
) -> tuple[ImportMissingInactiveLedger | None, bool]:
    """Returns ``(ledger, created_now)``."""
    existing = session.scalar(
        select(ImportMissingInactiveLedger).where(
            ImportMissingInactiveLedger.batch_id == batch_id
        )
    )
    if existing is not None:
        return existing, False
    settings = load_settings()
    daily_cap = int(
        getattr(settings, "import_missing_inactive_daily_cap", DEFAULT_MISSING_INACTIVE_DAILY_CAP)
        or 0
    )
    stamp = now()
    # Exemption follows the charged user (approver), not the committer/actor.
    if daily_cap > 0 and not is_admin(charge_user):
        cutoff = dump_dt(datetime.now(timezone.utc) - timedelta(hours=24))
        prior = int(
            session.scalar(
                select(func.coalesce(func.sum(ImportMissingInactiveLedger.count), 0)).where(
                    ImportMissingInactiveLedger.user_id == charge_user.id,
                    ImportMissingInactiveLedger.created_at >= cutoff,
                )
            )
            or 0
        )
        if prior + planned > daily_cap:
            raise ServiceError(
                f"Marking missing inactive would exceed your 24-hour cap "
                f"({daily_cap}; already used {prior}). Super Admin only above the cap.",
                403,
                "mark_missing_inactive",
            )
    row = ImportMissingInactiveLedger(
        user_id=charge_user.id,
        batch_id=batch_id,
        count=planned,
        created_at=stamp,
    )
    session.add(row)
    session.flush()
    return row, True


def reserve_missing_daily_cap(
    db: Session,
    batch: VoterImportBatch,
    actor: User,
    planned: int,
) -> tuple[ImportMissingInactiveLedger | None, bool]:
    """Reserve against the Manager 24h mark-missing ledger (actual count later).

    Returns ``(ledger, created_now)``. ``created_now`` is True only when this call
    inserted the ledger row — callers must release only then on CAS/apply failure.

    Charged to the approver (``batch.reviewed_by``), falling back to the committer.
    Unique on ``batch_id``: retries must not double-charge. Rollback does not refund.

    Postgres: ``FOR UPDATE`` on the charged user in the caller's session.
    SQLite: a short **separate** ``BEGIN IMMEDIATE`` session commits the ledger row
    **before** the caller's apply transaction starts writing, so two concurrent commits
    cannot both pass the sum check (SQLite ignores ``FOR UPDATE``).
    """
    if planned <= 0:
        return None, False
    existing = db.scalar(
        select(ImportMissingInactiveLedger).where(
            ImportMissingInactiveLedger.batch_id == batch.id
        )
    )
    if existing is not None:
        return existing, False

    charge_user_id = batch.reviewed_by or actor.id
    charge_user = db.get(User, charge_user_id) or actor
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        locked = db.execute(
            select(User).where(User.id == charge_user.id).with_for_update()
        ).scalar_one_or_none()
        if locked is None:
            raise ServiceError("Approver account not found for mark-missing cap", 500)
        return _reserve_ledger_in_session(
            db,
            batch_id=batch.id,
            charge_user=locked,
            actor=actor,
            planned=planned,
        )

    # SQLite: the engine forces deferred BEGIN via a listen hook, so take a raw
    # DBAPI connection with BEGIN IMMEDIATE (FOR UPDATE is a no-op on SQLite).
    # Release the caller's SHARED lock first so IMMEDIATE is not blocked.
    if db.in_transaction():
        db.commit()
    bind = db.get_bind()
    raw = bind.raw_connection()
    created_now = False
    try:
        cur = raw.cursor()
        try:
            cur.execute("BEGIN IMMEDIATE")
            # Existing ledger row for this batch?
            cur.execute(
                "SELECT id FROM import_missing_inactive_ledger WHERE batch_id = ?",
                (batch.id,),
            )
            if cur.fetchone() is not None:
                raw.commit()
                return (
                    db.scalar(
                        select(ImportMissingInactiveLedger).where(
                            ImportMissingInactiveLedger.batch_id == batch.id
                        )
                    ),
                    False,
                )
            settings = load_settings()
            daily_cap = int(
                getattr(
                    settings,
                    "import_missing_inactive_daily_cap",
                    DEFAULT_MISSING_INACTIVE_DAILY_CAP,
                )
                or 0
            )
            # Exemption follows the charged user (approver), not the committer/actor.
            if daily_cap > 0 and not is_admin(charge_user):
                cutoff = dump_dt(datetime.now(timezone.utc) - timedelta(hours=24))
                cur.execute(
                    "SELECT COALESCE(SUM(count), 0) FROM import_missing_inactive_ledger "
                    "WHERE user_id = ? AND created_at >= ?",
                    (charge_user_id, cutoff),
                )
                prior = int(cur.fetchone()[0] or 0)
                if prior + planned > daily_cap:
                    raw.rollback()
                    raise ServiceError(
                        f"Marking missing inactive would exceed your 24-hour cap "
                        f"({daily_cap}; already used {prior}). Super Admin only above the cap.",
                        403,
                        "mark_missing_inactive",
                    )
            stamp = now()
            cur.execute(
                "INSERT INTO import_missing_inactive_ledger "
                "(user_id, batch_id, count, created_at) VALUES (?, ?, ?, ?)",
                (charge_user_id, batch.id, planned, stamp),
            )
            raw.commit()
            created_now = True
        except ServiceError:
            raise
        except Exception:
            raw.rollback()
            raise
        finally:
            cur.close()
    finally:
        raw.close()
    return (
        db.scalar(
            select(ImportMissingInactiveLedger).where(
                ImportMissingInactiveLedger.batch_id == batch.id
            )
        ),
        created_now,
    )


def count_commit_revisions(rows: list[VoterImportRow], batch: VoterImportBatch) -> int:
    n = 0
    for row in rows:
        if row.row_decision != ROW_APPROVED:
            continue
        if row.classification == CLASS_MISSING and batch.mark_missing_inactive:
            n += 1
        elif row.classification in APPLY_CLASSES:
            if row.classification == CLASS_DELETED_EXISTING and not batch.restore_deleted:
                continue
            n += 1
    return n


def _apply_missing_row(
    db: Session,
    batch: VoterImportBatch,
    row: VoterImportRow,
    by_id: dict[str, Voter],
    rev_iter: Iterator[int],
) -> tuple[int, int]:
    """Returns (conflicts_delta, marked_inactive_delta)."""
    if not batch.mark_missing_inactive or not row.voter_id:
        row.row_decision = ROW_SKIPPED
        return 0, 0
    if not (batch.scope_confirmed and batch.scope_json):
        row.row_decision = ROW_SKIPPED
        row.invalid_reason = REASON_MISSING_INACTIVE_SKIPPED
        return 0, 0
    voter = by_id.get(row.voter_id)
    if voter is None or voter.deleted_at is not None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_MISSING_OR_INACTIVE
        return 1, 0
    if row.before_revision is not None and voter.revision != row.before_revision:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_CHANGED_SINCE_STAGING
        return 1, 0
    expected = voter.revision
    stamp = now()
    new_rev = _next_revision(rev_iter)
    result = db.execute(
        update(Voter)
        .where(Voter.voter_id == voter.voter_id, Voter.revision == expected)
        .values(
            deleted_at=stamp,
            revision=new_rev,
            updated_at=stamp,
            source_id=batch.source_id,
        )
    )
    if result.rowcount != 1:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_CHANGED_SINCE_STAGING
        return 1, 0
    voter.deleted_at = stamp
    voter.revision = new_rev
    voter.updated_at = stamp
    voter.source_id = batch.source_id
    row.applied_revision = new_rev
    return 0, 1


def _apply_new_row(
    db: Session,
    batch: VoterImportBatch,
    row: VoterImportRow,
    payload: dict[str, Any],
    by_id: dict[str, Voter],
    rev_iter: Iterator[int],
) -> int:
    voter_id = normalize_voter_id(row.voter_id or payload.get("voter_id") or "")
    existing = by_id.get(voter_id) or db.get(Voter, voter_id)
    if existing is not None and existing.deleted_at is None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_ALREADY_EXISTS
        return 1
    if existing is not None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_ALREADY_EXISTS_DELETED
        return 1
    voter = create_voter_from_payload(
        db,
        voter_id=voter_id,
        payload=payload,
        source_id=batch.source_id,
        revision=_next_revision(rev_iter),
    )
    row.applied_revision = voter.revision
    by_id[voter_id] = voter
    return 0


def _apply_restore_row(
    db: Session,
    batch: VoterImportBatch,
    row: VoterImportRow,
    payload: dict[str, Any],
    by_id: dict[str, Voter],
    rev_iter: Iterator[int],
) -> int:
    if not batch.restore_deleted:
        row.row_decision = ROW_SKIPPED
        row.invalid_reason = REASON_RESTORE_NOT_OPTED
        return 0
    if not row.voter_id:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_VOTER_REQUIRED
        return 1
    voter = by_id.get(row.voter_id)
    if voter is None or voter.deleted_at is None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_EXPECTED_SOFT_DELETED
        return 1
    if voter.hard_deleted_at is not None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_HARD_DELETED
        return 1
    if is_unrecoverable_soft_delete(voter):
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_UNRESTORABLE
        return 1
    clean = {k: v for k, v in payload.items() if not k.startswith("_")}
    live_before = {f: getattr(voter, f) for f in DATA_FIELDS if f != "voter_id"}
    live_before["deleted_at"] = voter.deleted_at
    changed_keys = [k for k in clean if k in DATA_FIELDS and k != "voter_id"]
    snap = {k: live_before.get(k) for k in changed_keys}
    snap["deleted_at"] = voter.deleted_at
    row.before_json = encode(snap)
    new_rev = cas_update_voter(
        db,
        voter,
        expected_revision=row.before_revision,
        payload=clean,
        source_id=batch.source_id,
        clear_deleted=True,
        new_revision=_next_revision(rev_iter),
    )
    if new_rev is None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_CHANGED_SINCE_STAGING
        return 1
    row.applied_revision = new_rev
    return 0


def _apply_matched_row(
    db: Session,
    batch: VoterImportBatch,
    row: VoterImportRow,
    payload: dict[str, Any],
    by_id: dict[str, Voter],
    rev_iter: Iterator[int],
) -> int:
    if not row.voter_id:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_VOTER_REQUIRED
        return 1
    voter = by_id.get(row.voter_id)
    if voter is None or voter.deleted_at is not None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_MISSING_OR_INACTIVE
        return 1
    if not payload:
        row.row_decision = ROW_SKIPPED
        return 0
    new_rev = cas_update_voter(
        db,
        voter,
        expected_revision=row.before_revision,
        payload=payload,
        source_id=batch.source_id,
        new_revision=_next_revision(rev_iter),
    )
    if new_rev is None:
        row.row_decision = ROW_CONFLICT
        row.invalid_reason = REASON_CHANGED_SINCE_STAGING
        return 1
    row.applied_revision = new_rev
    return 0


def apply_commit_rows(
    db: Session,
    batch: VoterImportBatch,
    *,
    actor: User,
    revisions: list[int] | None = None,
    ledger: ImportMissingInactiveLedger | None = None,
    skip_cap_reserve: bool = False,
) -> int:
    rows = list(
        db.scalars(select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)).all()
    )
    voter_ids = [r.voter_id for r in rows if r.voter_id]
    by_id = load_voters_by_ids(db, voter_ids)
    rev_pool = revisions if revisions is not None else allocate_revisions_for_apply(
        db, count_commit_revisions(rows, batch)
    )
    rev_iter = iter(rev_pool)
    conflicts = 0
    if not skip_cap_reserve and ledger is None:
        planned_missing = _planned_missing_inactive(rows, batch)
        ledger, _created_now = reserve_missing_daily_cap(db, batch, actor, planned_missing)
    marked_inactive = 0

    for row in rows:
        if row.row_decision != ROW_APPROVED:
            continue
        if row.classification not in APPLY_CLASSES.union({CLASS_MISSING}):
            continue
        if row.classification == CLASS_MISSING:
            c, m = _apply_missing_row(db, batch, row, by_id, rev_iter)
            conflicts += c
            marked_inactive += m
            continue
        payload = decode_json(row.payload_json)
        if row.classification == CLASS_NEW:
            conflicts += _apply_new_row(db, batch, row, payload, by_id, rev_iter)
        elif row.classification == CLASS_DELETED_EXISTING:
            conflicts += _apply_restore_row(db, batch, row, payload, by_id, rev_iter)
        else:
            conflicts += _apply_matched_row(db, batch, row, payload, by_id, rev_iter)

    if ledger is not None:
        ledger.count = marked_inactive
    batch.count_conflict = conflicts
    return conflicts


def _commit_batch_once(db: Session, batch_id: int, user: User) -> VoterImportBatch:
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    if batch.status != STATUS_APPROVED:
        raise ServiceError(NOT_APPROVED, 409, "status")
    if is_scrubbed_batch(db, batch):
        raise ServiceError(SCRUBBED_COMMIT_MESSAGE, 409, "scrubbed")
    rows = list(
        db.scalars(select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)).all()
    )
    needed = count_commit_revisions(rows, batch)
    # Cap reserve: Postgres same txn as CAS; SQLite early-commits then reverses only
    # a reservation created in this call (never a pre-existing ledger row).
    planned_missing = _planned_missing_inactive(rows, batch)
    ledger, created_now = reserve_missing_daily_cap(db, batch, user, planned_missing)
    stamp = now()
    from app.services.voter_imports.decisions import transition_batch

    from app.services.voter_imports.constants import hash_voter_id_for_import

    hashed = hash_voter_id_for_import(batch.filename or "upload") or "h:unknown"
    redacted_name = f"committed-{hashed[2:10] if hashed.startswith('h:') else 'file'}"
    try:
        batch = transition_batch(
            db,
            batch_id,
            from_status=STATUS_APPROVED,
            values={
                "status": STATUS_COMMITTED,
                "committed_at": stamp,
                "committed_by": user.id,
                "filename": redacted_name[:255],
            },
            conflict_message=NOT_APPROVED,
        )
        rev_pool = allocate_revisions_for_apply(db, needed)
        apply_commit_rows(
            db,
            batch,
            actor=user,
            revisions=rev_pool,
            ledger=ledger,
            skip_cap_reserve=True,
        )
        advance_pull_high_water(db)
        db.commit()
    except Exception:
        db.rollback()
        if created_now:
            release_missing_daily_cap_reservation(db, batch_id)
        raise
    db.refresh(batch)
    audit("commit", user, batch, conflicts=batch.count_conflict)
    return batch


def commit_batch(db: Session, batch_id: int, user: User) -> VoterImportBatch:
    """Apply an approved batch. On apply failure the batch stays ``approved`` (retryable).

    Retries a bounded number of times on SQLite ``OperationalError`` (database is locked).
    """
    last_exc: Exception | None = None
    for attempt in range(_COMMIT_LOCK_RETRIES):
        try:
            return _commit_batch_once(db, batch_id, user)
        except OperationalError as exc:
            last_exc = exc
            db.rollback()
            if "locked" not in str(exc).lower() or attempt + 1 >= _COMMIT_LOCK_RETRIES:
                raise ServiceError(
                    "Import commit could not acquire a database lock; try again",
                    503,
                    "commit",
                ) from exc
            time.sleep(_COMMIT_LOCK_SLEEP_SEC * (attempt + 1))
    if last_exc is None:  # pragma: no cover
        raise ServiceError("Import commit failed without an error", 500, "commit")
    raise last_exc
