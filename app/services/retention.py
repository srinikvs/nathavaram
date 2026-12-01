"""Change-request retention scrubbing and voter_id hashing.

Pure extraction from approvals.py (#75 M6) — behaviour unchanged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.errors import ServiceError
from app.models import Voter, VoterChangeRequest, VoterImportBatch, VoterImportRow
from app.services.voters import normalize_voter_id
from app.validation import dump_dt

logger = logging.getLogger("nathavaram.approvals")

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_CANCELLED = "cancelled"

SCRUBBED_MARKER_HARD_DELETE = {
    "_scrubbed": True,
    "note": "voter hard-deleted",
    "kind": "hard_delete",
}
SCRUBBED_MARKER_EXPIRY = {
    "_scrubbed": True,
    "note": "import batch expired",
    "kind": "expiry",
}
SCRUBBED_MARKER_RETENTION = {
    "_scrubbed": True,
    "note": "retention age scrub",
    "kind": "retention",
}
# Back-compat alias (hard-delete path).
SCRUBBED_MARKER = SCRUBBED_MARKER_HARD_DELETE
SCRUBBED_MESSAGE = "This change request was scrubbed after the voter was permanently deleted"
HARD_DELETE_CANCEL_NOTE = "Cancelled: voter permanently deleted"
SYSTEM_REVIEWER_ID = "system"
HASHED_VOTER_ID_PREFIX = "h:"
RETENTION_SCRUB_BATCH = 200
REVIEW_CODE_HARD_DELETE_CANCEL = "hard_delete_cancel"

# Terminal / decided only — never scrub pending or approved-but-uncommitted batches
# (those are expired separately, then scrubbed with the batch flag).
IMPORT_DECIDED_STATUSES = frozenset(
    {
        "rejected",
        "committed",
        "rolled_back",
        "partially_rolled_back",
        "expired",
        "failed",
    }
)


def retention_hash_salt(secret_key: str) -> str:
    """Derive a dedicated retention HMAC key from SECRET_KEY (fallback when unset)."""
    return hmac.new(
        secret_key.encode("utf-8"),
        b"retention-v1",
        hashlib.sha256,
    ).hexdigest()


def retention_hmac_key(*, secret_key: str, retention_hash_key: str | None = None) -> str:
    """Prefer NATHAVARAM_RETENTION_HASH_KEY; else derive via retention_hash_salt (#75 M7)."""
    if retention_hash_key and retention_hash_key.strip():
        return retention_hash_key.strip()
    return retention_hash_salt(secret_key)


def hash_voter_id_for_retention(voter_id: str, salt: str) -> str:
    """Salted HMAC of voter_id for retention scrub — keyed audit digest.

    Not encryption: the EPIC cannot be recovered from the digest alone, but a short
    EPIC space may be enumerable if the retention key leaks. Prefer a dedicated
    RETENTION_HASH_KEY so rotation does not require rotating SECRET_KEY.
    """
    digest = hmac.new(
        salt.encode("utf-8"),
        normalize_voter_id(voter_id).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    return f"{HASHED_VOTER_ID_PREFIX}{digest}"


def _now() -> str:
    return dump_dt(datetime.now(timezone.utc))


def _encode(data: dict | None) -> str:
    return json.dumps(data if data is not None else {}, ensure_ascii=False, sort_keys=True)


def _decode(raw: str) -> dict:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ServiceError("Corrupt change request payload", 500) from exc
    if not isinstance(value, dict):
        raise ServiceError("Corrupt change request payload", 500)
    return value


def is_scrubbed_payload(payload: dict) -> bool:
    return bool(payload.get("_scrubbed"))


def scrub_change_requests_for_voters(
    db: Session, voter_ids: list[str], *, hash_salt: str | None = None
) -> int:
    """Strip PII from payload/snapshot/review_note. Cancels any still-pending requests.

    When ``hash_salt`` is set, replaces raw ``voter_id`` with a salted HMAC token.
    """
    ids = [normalize_voter_id(v) for v in voter_ids if v]
    if not ids:
        return 0
    rows = list(
        db.scalars(select(VoterChangeRequest).where(VoterChangeRequest.voter_id.in_(ids))).all()
    )
    scrubbed = _encode(SCRUBBED_MARKER_HARD_DELETE)
    now = _now()
    for row in rows:
        row.payload_json = scrubbed
        row.snapshot_json = scrubbed
        if hash_salt and row.voter_id and not str(row.voter_id).startswith(HASHED_VOTER_ID_PREFIX):
            row.voter_id = hash_voter_id_for_retention(row.voter_id, hash_salt)
        if row.status == STATUS_PENDING:
            row.status = STATUS_CANCELLED
            row.reviewed_at = now
            row.reviewed_by = SYSTEM_REVIEWER_ID
            row.review_note = HARD_DELETE_CANCEL_NOTE
        else:
            row.review_note = None
    return len(rows)


def _hash_or_clear_filename(filename: str | None, hash_salt: str | None) -> str:
    name = (filename or "upload").strip() or "upload"
    # Idempotent: never re-hash an already-scrubbed filename.
    if name.startswith("scrubbed-") or name == "scrubbed.csv":
        return name
    if hash_salt:
        digest = hash_voter_id_for_retention(name, hash_salt)
        return f"scrubbed-{digest[2:10]}.csv" if digest.startswith("h:") else "scrubbed.csv"
    return "scrubbed.csv"


def _scrub_rollback_skipped_json(
    raw: str | None, *, hash_salt: str | None
) -> str | None:
    """Clear or hash any voter_id values inside rollback_skipped_json."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, list):
        return None
    cleaned: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        vid = item.get("voter_id")
        if isinstance(vid, str) and vid and not vid.startswith(HASHED_VOTER_ID_PREFIX):
            # Hash only — never store a truncated EPIC prefix in rollback_skipped_json.
            vid = hash_voter_id_for_retention(vid, hash_salt) if hash_salt else None
        entry = {k: v for k, v in item.items() if k != "voter_id"}
        entry["voter_id"] = vid
        # Prefer reason codes; drop free-text that might embed EPICs.
        if "reason" in entry and isinstance(entry["reason"], str):
            entry["reason"] = entry["reason"].split(":")[0].strip()[:64]
        cleaned.append(entry)
    return json.dumps(cleaned, ensure_ascii=False, sort_keys=True) if cleaned else None


def scrub_import_rows_for_voters(
    db: Session, voter_ids: list[str], *, hash_salt: str | None = None
) -> int:
    """Strip PII from staged import rows for hard-deleted voters and exclude them.

    Only those voters' rows are scrubbed and marked ``row_decision=skipped`` with
    reason ``voter_deleted``. The rest of each batch stays committable; the batch is
    **not** marked ``retention_scrubbed`` (that flag is batch-level retention only).
    For rows on a committed batch, append a ``rollback_skipped`` entry so rollback
    does not silently drop them.
    """
    from app.services.voter_imports.constants import (
        REASON_VOTER_DELETED,
        ROW_SKIPPED,
        STATUS_COMMITTED,
        STATUS_PARTIALLY_ROLLED_BACK,
        hash_voter_id_for_import,
    )

    ids = [normalize_voter_id(v) for v in voter_ids if v]
    if not ids:
        return 0
    scrubbed = _encode(SCRUBBED_MARKER_HARD_DELETE)
    count = 0
    touched_batches: dict[int, VoterImportBatch] = {}
    from app.services.voter_imports.constants import RETENTION_ID_IN_CHUNK

    # Chunk for SQLite bind limits.
    for i in range(0, len(ids), RETENTION_ID_IN_CHUNK):
        chunk = ids[i : i + RETENTION_ID_IN_CHUNK]
        rows = list(
            db.scalars(select(VoterImportRow).where(VoterImportRow.voter_id.in_(chunk))).all()
        )
        for row in rows:
            raw_id = row.voter_id
            display_id = (
                hash_voter_id_for_retention(raw_id, hash_salt)
                if hash_salt and raw_id and not str(raw_id).startswith(HASHED_VOTER_ID_PREFIX)
                else hash_voter_id_for_import(raw_id)
            )
            row.payload_json = scrubbed
            row.before_json = scrubbed
            row.diff_json = scrubbed
            row.row_decision = ROW_SKIPPED
            row.invalid_reason = REASON_VOTER_DELETED
            if hash_salt and row.voter_id and not str(row.voter_id).startswith(HASHED_VOTER_ID_PREFIX):
                row.voter_id = hash_voter_id_for_retention(row.voter_id, hash_salt)
            else:
                row.voter_id = hash_voter_id_for_import(row.voter_id)
            batch = touched_batches.get(row.batch_id)
            if batch is None:
                batch = db.get(VoterImportBatch, row.batch_id)
                if batch is not None:
                    touched_batches[row.batch_id] = batch
            if batch is not None and batch.status in {
                STATUS_COMMITTED,
                STATUS_PARTIALLY_ROLLED_BACK,
            }:
                skipped: list = []
                if batch.rollback_skipped_json:
                    try:
                        skipped = json.loads(batch.rollback_skipped_json)
                        if not isinstance(skipped, list):
                            skipped = []
                    except json.JSONDecodeError:
                        skipped = []
                skipped.append(
                    {
                        "voter_id": display_id,
                        "reason": REASON_VOTER_DELETED,
                        "row_id": row.id,
                    }
                )
                batch.rollback_skipped_json = json.dumps(
                    skipped, ensure_ascii=False, sort_keys=True
                )
            count += 1
    return count


def _voter_is_deleted_for_retention_hash(db: Session, voter_id: str) -> bool:
    """True when the voter row is soft- or hard-deleted (safe to hash the EPIC)."""
    key = normalize_voter_id(voter_id)
    if not key or key.startswith(HASHED_VOTER_ID_PREFIX):
        return False
    return key in _deleted_voter_ids(db, [key])


def _deleted_voter_ids(db: Session, voter_ids: list[str]) -> set[str]:
    """Return the subset of voter_ids that exist and are soft- or hard-deleted."""
    keys = [
        normalize_voter_id(v)
        for v in voter_ids
        if v and not str(v).startswith(HASHED_VOTER_ID_PREFIX)
    ]
    if not keys:
        return set()
    from app.services.voter_imports.constants import RETENTION_ID_IN_CHUNK

    found: set[str] = set()
    for i in range(0, len(keys), RETENTION_ID_IN_CHUNK):
        chunk = keys[i : i + RETENTION_ID_IN_CHUNK]
        rows = db.scalars(
            select(Voter.voter_id).where(
                Voter.voter_id.in_(chunk),
                Voter.deleted_at.is_not(None),
            )
        ).all()
        found.update(rows)
    return found


def scrub_expired_decided_requests(
    db: Session,
    retention_days: int,
    *,
    should_stop: Callable[[], bool] | None = None,
    hash_salt: str | None = None,
) -> int:
    """Scrub payload/snapshot PII on decided requests older than retention_days.

    Keeps audit metadata. When ``hash_salt`` is set, replaces raw ``voter_id`` with a
    salted HMAC (see ``hash_voter_id_for_retention``). Processes in id-keyset batches.
    ``should_stop`` (optional) is checked between batches so lifespan shutdown can interrupt
    a long scrub before the DB engine is disposed.
    """
    if retention_days < 1:
        return 0
    if hash_salt is None:
        from app.config import load_settings

        settings = load_settings()
        hash_salt = retention_hmac_key(
            secret_key=settings.secret_key,
            retention_hash_key=getattr(settings, "retention_hash_key", None),
        )
    cutoff = dump_dt(datetime.now(timezone.utc) - timedelta(days=retention_days))
    scrubbed = _encode(SCRUBBED_MARKER_RETENTION)
    count = 0
    after_id = 0
    while True:
        if should_stop is not None and should_stop():
            break
        rows = list(
            db.scalars(
                select(VoterChangeRequest)
                .where(
                    VoterChangeRequest.id > after_id,
                    VoterChangeRequest.status.in_(
                        (STATUS_APPROVED, STATUS_REJECTED, STATUS_CANCELLED)
                    ),
                    func.coalesce(
                        VoterChangeRequest.reviewed_at, VoterChangeRequest.submitted_at
                    )
                    < cutoff,
                    # Skip rows already retention-/hard-delete scrubbed.
                    VoterChangeRequest.payload_json != scrubbed,
                )
                .order_by(VoterChangeRequest.id.asc())
                .limit(RETENTION_SCRUB_BATCH)
            ).all()
        )
        if not rows:
            break
        batch = 0
        for row in rows:
            after_id = row.id
            try:
                payload = _decode(row.payload_json)
            except ServiceError:
                payload = {}
            if is_scrubbed_payload(payload):
                continue
            row.payload_json = scrubbed
            row.snapshot_json = scrubbed
            # Free-text review notes can hold names/mobiles; clear with the payloads.
            row.review_note = None
            # Hash voter_id only when the voter is soft-/hard-deleted (#74 M3).
            if (
                row.voter_id
                and not str(row.voter_id).startswith(HASHED_VOTER_ID_PREFIX)
                and _voter_is_deleted_for_retention_hash(db, row.voter_id)
            ):
                row.voter_id = hash_voter_id_for_retention(row.voter_id, hash_salt)
            batch += 1
        if batch:
            db.commit()
            count += batch
        if len(rows) < RETENTION_SCRUB_BATCH:
            break
    if count:
        logger.info(
            "Scrubbed PII from %s decided change requests older than %s days",
            count,
            retention_days,
        )
    return count


def run_import_retention_pass(
    db: Session,
    *,
    import_retention_days: int,
    pending_max_days: int,
    should_stop: Callable[[], bool] | None = None,
    hash_salt: str | None = None,
) -> int:
    """Import age-scrub + pending expiry — independent of change-request retention days."""
    count = scrub_expired_import_batches(
        db, import_retention_days, should_stop=should_stop, hash_salt=hash_salt
    )
    count += expire_stale_import_batches(
        db, pending_max_days, should_stop=should_stop, hash_salt=hash_salt
    )
    return count


def scrub_import_batch_pii_immediate(
    db: Session,
    batch: VoterImportBatch,
    *,
    hash_salt: str | None = None,
    keep_review_note: bool = True,
) -> int:
    """Scrub staged row PII now (reject / failed auto-commit). Sets ``retention_scrubbed``.

    Keeps ``review_note`` by default (rejection reason / AUTO_COMMIT_FAILED code).
    """
    if batch.retention_scrubbed:
        return 0
    if hash_salt is None:
        from app.config import load_settings

        settings = load_settings()
        hash_salt = retention_hmac_key(
            secret_key=settings.secret_key,
            retention_hash_key=getattr(settings, "retention_hash_key", None),
        )
    scrubbed = _encode(SCRUBBED_MARKER_RETENTION)
    count = 0
    rows = list(
        db.scalars(select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)).all()
    )
    for row in rows:
        row.payload_json = scrubbed
        row.before_json = scrubbed
        row.diff_json = scrubbed
        row.invalid_reason = None
        if (
            hash_salt
            and row.voter_id
            and not str(row.voter_id).startswith(HASHED_VOTER_ID_PREFIX)
        ):
            row.voter_id = hash_voter_id_for_retention(row.voter_id, hash_salt)
        count += 1
    batch.rollback_skipped_json = _scrub_rollback_skipped_json(
        batch.rollback_skipped_json, hash_salt=hash_salt
    )
    batch.filename = _hash_or_clear_filename(batch.filename, hash_salt)
    if not keep_review_note:
        batch.review_note = None
    batch.retention_scrubbed = True
    return count


def scrub_expired_import_batches(
    db: Session,
    retention_days: int,
    *,
    should_stop: Callable[[], bool] | None = None,
    hash_salt: str | None = None,
) -> int:
    """Scrub payload/before/diff PII on decided import batches older than retention_days."""
    if retention_days < 1:
        return 0
    if hash_salt is None:
        from app.config import load_settings

        settings = load_settings()
        hash_salt = retention_hmac_key(
            secret_key=settings.secret_key,
            retention_hash_key=getattr(settings, "retention_hash_key", None),
        )
    cutoff = dump_dt(datetime.now(timezone.utc) - timedelta(days=retention_days))
    scrubbed = _encode(SCRUBBED_MARKER_RETENTION)
    count = 0
    after_id = 0
    while True:
        if should_stop is not None and should_stop():
            break
        batches = list(
            db.scalars(
                select(VoterImportBatch)
                .where(
                    VoterImportBatch.id > after_id,
                    VoterImportBatch.status.in_(tuple(IMPORT_DECIDED_STATUSES)),
                    VoterImportBatch.retention_scrubbed.is_(False),
                    func.coalesce(
                        VoterImportBatch.rolled_back_at,
                        VoterImportBatch.committed_at,
                        VoterImportBatch.reviewed_at,
                        VoterImportBatch.submitted_at,
                    )
                    < cutoff,
                )
                .order_by(VoterImportBatch.id.asc())
                .limit(RETENTION_SCRUB_BATCH)
            ).all()
        )
        if not batches:
            break
        batch_scrubbed = 0
        for batch in batches:
            after_id = batch.id
            rows = list(
                db.scalars(
                    select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
                ).all()
            )
            for row in rows:
                try:
                    payload = _decode(row.payload_json)
                except ServiceError:
                    payload = {}
                already = is_scrubbed_payload(payload)
                # Always clear/hash invalid_reason and EPIC — including already-scrubbed rows.
                if row.invalid_reason is not None:
                    row.invalid_reason = None
                if (
                    hash_salt
                    and row.voter_id
                    and not str(row.voter_id).startswith(HASHED_VOTER_ID_PREFIX)
                ):
                    row.voter_id = hash_voter_id_for_retention(row.voter_id, hash_salt)
                if already:
                    continue
                row.payload_json = scrubbed
                row.before_json = scrubbed
                row.diff_json = scrubbed
                batch_scrubbed += 1
            # Always scrub batch-level fields that may hold EPICs / filenames.
            cleaned_skipped = _scrub_rollback_skipped_json(
                batch.rollback_skipped_json, hash_salt=hash_salt
            )
            if cleaned_skipped != batch.rollback_skipped_json:
                batch.rollback_skipped_json = cleaned_skipped
            new_name = _hash_or_clear_filename(batch.filename, hash_salt)
            if batch.filename != new_name:
                batch.filename = new_name
            batch.review_note = None
            # Every batch we process is flagged, even if payloads were already scrubbed.
            batch.retention_scrubbed = True
        db.commit()
        count += batch_scrubbed
        if len(batches) < RETENTION_SCRUB_BATCH:
            break
    if count:
        logger.info(
            "Scrubbed PII from %s import staging rows older than %s days",
            count,
            retention_days,
        )
    return count


def expire_stale_import_batches(
    db: Session,
    pending_max_days: int,
    *,
    should_stop: Callable[[], bool] | None = None,
    hash_salt: str | None = None,
) -> int:
    """Expire pending/approved batches older than pending_max_days and scrub their PII.

    Uses a conditional UPDATE so a concurrent commit/approve wins the race; only
    batches that actually transitioned are scrubbed.
    """
    from sqlalchemy import update

    if pending_max_days < 1:
        return 0
    if hash_salt is None:
        from app.config import load_settings

        settings = load_settings()
        hash_salt = retention_hmac_key(
            secret_key=settings.secret_key,
            retention_hash_key=getattr(settings, "retention_hash_key", None),
        )
    cutoff = dump_dt(datetime.now(timezone.utc) - timedelta(days=pending_max_days))
    scrubbed = _encode(SCRUBBED_MARKER_EXPIRY)
    count = 0
    after_id = 0
    audit = logging.getLogger("nathavaram.audit")
    while True:
        if should_stop is not None and should_stop():
            break
        candidates = list(
            db.execute(
                select(VoterImportBatch.id, VoterImportBatch.status)
                .where(
                    VoterImportBatch.id > after_id,
                    VoterImportBatch.status.in_(("pending", "approved")),
                    VoterImportBatch.submitted_at < cutoff,
                )
                .order_by(VoterImportBatch.id.asc())
                .limit(RETENTION_SCRUB_BATCH)
            ).all()
        )
        if not candidates:
            break
        for batch_id, prior in candidates:
            after_id = batch_id
            stamp = _now()
            result = db.execute(
                update(VoterImportBatch)
                .where(
                    VoterImportBatch.id == batch_id,
                    VoterImportBatch.status.in_(("pending", "approved")),
                    VoterImportBatch.submitted_at < cutoff,
                )
                .values(
                    status="expired",
                    retention_scrubbed=True,
                    reviewed_at=stamp,
                    reviewed_by=SYSTEM_REVIEWER_ID,
                )
            )
            if result.rowcount != 1:
                continue
            batch = db.get(VoterImportBatch, batch_id)
            if batch is None:
                continue
            expire_note = f"Expired after {pending_max_days} days without commit"
            note = (batch.review_note or "").strip()
            batch.review_note = f"{note}\n{expire_note}".strip() if note else expire_note
            rows = list(
                db.scalars(
                    select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
                ).all()
            )
            for row in rows:
                row.payload_json = scrubbed
                row.before_json = scrubbed
                row.diff_json = scrubbed
                row.invalid_reason = None
                # After retention, hash EPICs as well (not only deleted voters).
                if (
                    hash_salt
                    and row.voter_id
                    and not str(row.voter_id).startswith(HASHED_VOTER_ID_PREFIX)
                ):
                    row.voter_id = hash_voter_id_for_retention(row.voter_id, hash_salt)
                count += 1
            batch.rollback_skipped_json = _scrub_rollback_skipped_json(
                batch.rollback_skipped_json, hash_salt=hash_salt
            )
            batch.filename = _hash_or_clear_filename(batch.filename, hash_salt)
            audit.info(
                "import_audit action=expire actor_id=%s batch_id=%s prior_status=%s",
                SYSTEM_REVIEWER_ID,
                batch.id,
                prior,
            )
        db.commit()
        if len(candidates) < RETENTION_SCRUB_BATCH:
            break
    if count:
        logger.info(
            "Expired and scrubbed %s import staging rows older than %s days",
            count,
            pending_max_days,
        )
    return count
