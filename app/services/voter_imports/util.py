"""Small shared helpers for staged imports."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session

from app.constants import DATA_FIELDS
from app.errors import ServiceError
from app.models import User, Voter, VoterImportBatch, VoterImportRow
from app.services.retention import SCRUBBED_MARKER
from app.services.voter_imports.constants import IN_CHUNK
from app.validation import dump_dt

logger = logging.getLogger("nathavaram.voter_imports")
audit_logger = logging.getLogger("nathavaram.audit")


def now() -> str:
    return dump_dt(datetime.now(timezone.utc))


def encode(data: Any) -> str:
    return json.dumps(data if data is not None else {}, ensure_ascii=False, sort_keys=True)


def decode_json(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ServiceError("Corrupt import staging payload", 500) from exc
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
    """True when any staging row in the batch carries the retention scrub marker."""
    marker = json.dumps(SCRUBBED_MARKER, ensure_ascii=False, sort_keys=True)
    # Exact marker match (encode uses sort_keys=True) — covers payload/before/diff.
    return bool(
        db.scalar(
            select(
                exists().where(
                    VoterImportRow.batch_id == batch.id,
                    or_(
                        VoterImportRow.payload_json == marker,
                        VoterImportRow.before_json == marker,
                        VoterImportRow.diff_json == marker,
                    ),
                )
            )
        )
    )
