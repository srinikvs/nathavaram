"""Small shared helpers for staged imports."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.constants import DATA_FIELDS
from app.errors import ServiceError
from app.models import User, Voter, VoterImportBatch
from app.services.voter_imports.constants import IN_CHUNK
from app.validation import dump_dt

logger = logging.getLogger("nathavaram.voter_imports")
audit_logger = logging.getLogger("nathavaram.audit")


def now() -> str:
    return dump_dt(datetime.now(timezone.utc))


def encode(data: Any) -> str:
    return json.dumps(data if data is not None else {}, ensure_ascii=False, sort_keys=True)


def loads_json(raw: str | None) -> Any:
    """Parse staging JSON (object or array). Empty/None → ``None``."""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ServiceError("Corrupt import staging payload", 500) from exc


def decode_json(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    value = loads_json(raw)
    if not isinstance(value, dict):
        raise ServiceError("Corrupt import staging payload", 500)
    return value


def snapshot_voter(voter: Voter) -> dict[str, Any]:
    return {field: getattr(voter, field) for field in DATA_FIELDS}


def audit(action: str, actor: User, batch: VoterImportBatch, **extra: Any) -> None:
    parts = " ".join(f"{k}={v}" for k, v in sorted(extra.items()))
    audit_logger.info(
        "import_audit action=%s actor_id=%s actor=%s batch_id=%s type=%s status=%s %s",
        action,
        actor.id,
        actor.username,
        batch.id,
        batch.import_type,
        batch.status,
        parts.strip(),
    )


def chunked(ids: list[str], size: int = IN_CHUNK) -> Iterable[list[str]]:
    for i in range(0, len(ids), size):
        yield ids[i : i + size]


def load_voters_by_ids(db: Session, voter_ids: list[str]) -> dict[str, Voter]:
    by_id: dict[str, Voter] = {}
    for chunk in chunked(voter_ids):
        for row in db.scalars(select(Voter).where(Voter.voter_id.in_(chunk))).all():
            by_id[row.voter_id] = row
    return by_id


def is_scrubbed_batch(db: Session, batch: VoterImportBatch) -> bool:
    """True only for batch-level retention scrub (not per-row hard-delete scrubbing)."""
    if getattr(batch, "retention_scrubbed", False):
        return True
    # Re-read in case the ORM instance is stale.
    fresh = db.get(VoterImportBatch, batch.id)
    return bool(fresh is not None and fresh.retention_scrubbed)


def allocate_revisions_for_apply(db: Session, count: int) -> list[int]:
    """Reserve ``count`` revisions in the *current* transaction (no mid-flow commit).

    Must run in the same transaction as the voter writes so ``sync_state.current_revision``
    is never visible to ``pull_changes`` before the matching ``Voter.revision`` rows exist.
    Prefer calling this immediately before ``db.commit()`` after the apply loop has
    determined how many revisions are needed — or at the start of that same apply txn.
    """
    from app.services.revision import allocate_revisions

    if count <= 0:
        return []
    return allocate_revisions(db, count)


# Back-compat alias — does **not** commit (name kept for older call sites/tests).
allocate_revisions_short = allocate_revisions_for_apply
