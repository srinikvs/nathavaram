"""Staged Full/Partial voter imports with Manager/Admin approval.

Upload parses into staging tables only. Production ``voters`` change on commit
(one transaction). Updates write only changed/supplied fields with optimistic
concurrency against ``before_revision`` / ``before_json``. Rollback restores only
fields this batch applied.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Iterable

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import Settings, load_settings
from app.constants import (
    DATA_FIELDS,
    IMPORT_ROW_LIMIT,
    LABEL_BY_FIELD,
    NORMALIZED_DROPPED_HEADERS,
    NORMALIZED_HEADER_FIELDS,
    OPTIONAL_IMPORT_FIELDS,
    VOTER_COLUMNS,
    normalize_header,
)
from app.errors import ServiceError
from app.models import User, Voter, VoterImportBatch, VoterImportRow
from app.permissions import (
    can_review_imports,
    can_rollback_import,
    can_upload_staged_import,
)
from app.schemas import VoterWrite
from app.services.impex import (
    ImportRejected,
    _clean_message,
    _decode,
    _read_xlsx,
    detect_upload_kind,
)
from app.services.revision import allocate_revision
from app.services.voters import (
    is_unrecoverable_soft_delete,
    normalize_voter_id,
    soft_delete_voter,
)
from app.validation import csv_unsafe, dump_dt

logger = logging.getLogger("nathavaram.voter_imports")
audit_logger = logging.getLogger("nathavaram.audit")

TYPE_FULL = "full"
TYPE_PARTIAL = "partial"
TYPES = frozenset({TYPE_FULL, TYPE_PARTIAL})

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_COMMITTED = "committed"
STATUS_ROLLED_BACK = "rolled_back"

CLASS_NEW = "new"
CLASS_MATCHED_CHANGED = "matched_changed"
CLASS_MATCHED_UNCHANGED = "matched_unchanged"
CLASS_DUPLICATE = "duplicate"
CLASS_INVALID = "invalid"
CLASS_MISSING = "missing"

ROW_APPROVED = "approved"
ROW_REJECTED = "rejected"
ROW_CONFLICT = "conflict"
ROW_SKIPPED = "skipped"

SCOPE_FIELDS = ("village", "booth", "ward", "panchayath", "mandal", "constituency")
APPLY_CLASSES = frozenset({CLASS_NEW, CLASS_MATCHED_CHANGED})
REVIEW_NOTE_MAX = 2000
SELF_APPROVE_MESSAGE = "You cannot approve or commit your own import batch"
NOT_PENDING = "Only a pending import can be reviewed"
NOT_APPROVED = "Only an approved import can be committed"
NOT_COMMITTED = "Only a committed import can be rolled back"
# SQLite default bind limit is 999; leave headroom for other predicates.
IN_CHUNK = 900


def _now() -> str:
    return dump_dt(datetime.now(timezone.utc))


def _encode(data: Any) -> str:
    return json.dumps(data if data is not None else {}, ensure_ascii=False, sort_keys=True)


def _decode_json(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ServiceError("Corrupt import staging payload", 500) from exc
    if not isinstance(value, dict):
        raise ServiceError("Corrupt import staging payload", 500)
    return value


def _audit(action: str, actor: User, batch: VoterImportBatch, **extra: Any) -> None:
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


def snapshot_voter(voter: Voter) -> dict[str, Any]:
    return {field: getattr(voter, field) for field in DATA_FIELDS}


def approval_required(import_type: str, settings: Settings | None = None) -> bool:
    cfg = settings or load_settings()
    if import_type == TYPE_FULL:
        return bool(cfg.import_approval_full)
    if import_type == TYPE_PARTIAL:
        return bool(cfg.import_approval_partial)
    raise ServiceError("Unknown import type", 400, "import_type")


def selected_fields_list(batch: VoterImportBatch) -> list[str] | None:
    if not batch.selected_fields_json:
        return None
    data = json.loads(batch.selected_fields_json)
    if not isinstance(data, list):
        return None
    return [str(item) for item in data]


def ensure_can_upload(user: User) -> None:
    if not can_upload_staged_import(user):
        raise ServiceError("Not allowed to upload imports", 403)


def ensure_can_view(batch: VoterImportBatch, user: User) -> None:
    if can_review_imports(user):
        return
    if batch.submitted_by == user.id:
        return
    raise ServiceError("Not allowed to view this import", 403)


def ensure_can_review(user: User, batch: VoterImportBatch) -> None:
    if not can_review_imports(user):
        raise ServiceError("Manager or Super Admin role required", 403)
    if batch.submitted_by == user.id:
        raise ServiceError(SELF_APPROVE_MESSAGE, 403)


def get_batch(db: Session, batch_id: int) -> VoterImportBatch:
    row = db.get(VoterImportBatch, batch_id)
    if row is None:
        raise ServiceError("Import batch not found", 404)
    return row


def list_batches(
    db: Session,
    user: User,
    *,
    status: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[VoterImportBatch], int]:
    page_size = min(max(1, page_size), 100)
    page = max(1, page)
    filters = []
    if not can_review_imports(user):
        filters.append(VoterImportBatch.submitted_by == user.id)
    if status:
        filters.append(VoterImportBatch.status == status)
    count_stmt = select(func.count()).select_from(VoterImportBatch)
    if filters:
        count_stmt = count_stmt.where(*filters)
    total = int(db.scalar(count_stmt) or 0)
    stmt = select(VoterImportBatch)
    if filters:
        stmt = stmt.where(*filters)
    rows = list(
        db.scalars(
            stmt.order_by(VoterImportBatch.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    )
    return rows, total


def _chunked(ids: list[str], size: int = IN_CHUNK) -> Iterable[list[str]]:
    for i in range(0, len(ids), size):
        yield ids[i : i + size]


def _load_voters_by_ids(db: Session, voter_ids: list[str]) -> dict[str, Voter]:
    by_id: dict[str, Voter] = {}
    for chunk in _chunked(voter_ids):
        for row in db.scalars(select(Voter).where(Voter.voter_id.in_(chunk))).all():
            by_id[row.voter_id] = row
    return by_id


def _map_headers(headers: list[str], label: str) -> list[str]:
    if any(not name for name in headers):
        raise ImportRejected(f"{label} header contains an empty column name")
    if len(set(headers)) != len(headers):
        raise ImportRejected(f"{label} header contains duplicate column names")
    keys = [normalize_header(name) for name in headers]
    extra = [
        name
        for name, key in zip(headers, keys)
        if key not in NORMALIZED_HEADER_FIELDS and key not in NORMALIZED_DROPPED_HEADERS
    ]
    fields = [NORMALIZED_HEADER_FIELDS[key] for key in keys if key in NORMALIZED_HEADER_FIELDS]
    if len(set(fields)) != len(fields):
        raise ImportRejected(
            f"{label} header contains the same column twice (old and new names mixed)"
        )
    missing = [
        column_label
        for field, column_label in VOTER_COLUMNS
        if field not in fields and field not in OPTIONAL_IMPORT_FIELDS
    ]
    if missing or extra:
        parts = []
        if missing:
            parts.append("missing " + ", ".join(missing))
        if extra:
            parts.append("unexpected " + ", ".join(extra))
        raise ImportRejected(
            f"{label} columns must match the voter list exactly: " + "; ".join(parts)
        )
    return fields


def _raw_to_payload(raw: dict[str, str]) -> dict[str, Any]:
    return {
        NORMALIZED_HEADER_FIELDS[normalize_header(key)]: csv_unsafe(value)
        for key, value in raw.items()
        if normalize_header(key) in NORMALIZED_HEADER_FIELDS
    }


def _parse_table(
    headers: list[str],
    rows: Iterable[tuple[int, dict[str, str]]],
    label: str,
) -> tuple[list[tuple[int, dict[str, Any]]], int]:
    _map_headers(headers, label)
    out: list[tuple[int, dict[str, Any]]] = []
    rows_read = 0
    for offset, raw in rows:
        rows_read += 1
        if rows_read > IMPORT_ROW_LIMIT:
            raise ImportRejected(f"{label} exceeds {IMPORT_ROW_LIMIT} data rows")
        out.append((offset, _raw_to_payload(raw)))
    return out, rows_read


def _read_upload(filename: str, payload: bytes) -> tuple[list[str], list[tuple[int, dict[str, str]]], str]:
    kind = detect_upload_kind(filename, payload)
    if kind == "xlsx":
        headers, rows = _read_xlsx(payload)
        return headers, rows, "Excel file"
    text = _decode(payload)
    if not text.strip():
        raise ImportRejected("CSV is empty")
    import csv
    import io

    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise ImportRejected("CSV has no header row")
    headers = [name.strip() if name is not None else "" for name in reader.fieldnames]
    rows = [
        (
            offset,
            {
                key.strip(): (value or "")
                for key, value in raw.items()
                if key is not None and isinstance(value, (str, type(None)))
            },
        )
        for offset, raw in enumerate(reader, start=2)
    ]
    return headers, rows, "CSV"


def _infer_scope(payloads: list[dict[str, Any]]) -> dict[str, str]:
    """Unanimous non-blank scope fields. Any blank on a field excludes that field."""
    if not payloads:
        return {}
    scope: dict[str, str] = {}
    for field in SCOPE_FIELDS:
        values = [str(p.get(field) or "").strip() for p in payloads]
        unique = set(values)
        if len(unique) == 1:
            only = next(iter(unique))
            if only:
                scope[field] = only
    return scope


def _field_diff(
    before: dict[str, Any] | None,
    after: dict[str, Any],
    *,
    fields: list[str] | None,
    clear_blanks: bool,
) -> dict[str, dict[str, Any]]:
    """field → {existing, imported} for values that would change."""
    watch = fields if fields is not None else [f for f in DATA_FIELDS if f != "voter_id"]
    before = before or {}
    diffs: dict[str, dict[str, Any]] = {}
    for field in watch:
        if field == "voter_id":
            continue
        if fields is not None and field not in after and field not in before:
            # selected-fields mode: only consider keys present in the imported payload
            if field not in after:
                continue
        imported = after.get(field)
        blank = imported is None or imported == ""
        if blank and not clear_blanks and before:
            continue
        existing = before.get(field)
        if existing != imported:
            if field == "is_local" and existing is not None and imported is not None:
                if bool(existing) == bool(imported):
                    continue
            diffs[field] = {"existing": existing, "imported": imported}
    return diffs


def _apply_partial_values(
    existing: dict[str, Any],
    incoming: dict[str, Any],
    *,
    selected: list[str] | None,
    clear_blanks: bool,
) -> dict[str, Any]:
    """Merge incoming into existing for validation of a partial update."""
    out = dict(existing)
    keys = selected if selected is not None else [f for f in DATA_FIELDS if f != "voter_id"]
    for field in keys:
        if field == "voter_id" or field not in incoming:
            continue
        value = incoming[field]
        blank = value is None or value == ""
        if blank and not clear_blanks:
            continue
        out[field] = value
    return out


def _changed_payload(diffs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Only the imported values that will be written on commit."""
    return {field: meta["imported"] for field, meta in diffs.items()}


def _validate_write(payload: dict[str, Any]) -> tuple[VoterWrite | None, str | None]:
    try:
        return VoterWrite.model_validate(payload), None
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = first.get("loc") or ()
        field = str(loc[-1]) if loc else None
        display = LABEL_BY_FIELD.get(field, field) if field else None
        msg = _clean_message(first["msg"])
        if display:
            return None, f"{display}: {msg}"
        return None, msg


def _auto_approve_rows(db: Session, batch: VoterImportBatch) -> None:
    for row in db.scalars(
        select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
    ).all():
        if row.row_decision is not None:
            continue
        if row.classification in APPLY_CLASSES or (
            row.classification == CLASS_MISSING and batch.mark_missing_inactive
        ):
            row.row_decision = ROW_APPROVED
        elif row.classification in {CLASS_INVALID, CLASS_DUPLICATE}:
            row.row_decision = ROW_REJECTED


def _transition_batch(
    db: Session,
    batch_id: int,
    *,
    from_status: str,
    values: dict[str, Any],
    conflict_message: str,
) -> VoterImportBatch:
    result = db.execute(
        update(VoterImportBatch)
        .where(VoterImportBatch.id == batch_id, VoterImportBatch.status == from_status)
        .values(**values)
    )
    if result.rowcount != 1:
        raise ServiceError(conflict_message, 409, "status")
    db.flush()
    return get_batch(db, batch_id)


def stage_import(
    db: Session,
    user: User,
    *,
    import_type: str,
    filename: str,
    payload: bytes,
    source_id: str,
    clear_blanks: bool = False,
    selected_fields: list[str] | None = None,
    explicit_scope: dict[str, str] | None = None,
    scope_confirmed: bool = False,
    settings: Settings | None = None,
) -> VoterImportBatch:
    ensure_can_upload(user)
    if import_type not in TYPES:
        raise ServiceError("import_type must be full or partial", 400, "import_type")
    if import_type == TYPE_FULL and selected_fields is not None:
        raise ServiceError("selected_fields is only valid for partial imports", 400, "selected_fields")
    if selected_fields is not None:
        if not selected_fields:
            raise ServiceError(
                "Select at least one field when using selected-fields mode",
                400,
                "selected_fields",
            )
        bad = [f for f in selected_fields if f not in DATA_FIELDS or f == "voter_id"]
        if bad:
            raise ServiceError(f"Unknown selected fields: {', '.join(bad)}", 400, "selected_fields")

    headers, raw_rows, label = _read_upload(filename, payload)
    mapped, rows_read = _parse_table(headers, raw_rows, label)
    if rows_read == 0:
        raise ImportRejected(f"{label} has no data rows")

    cfg = settings or load_settings()
    needs_approval = approval_required(import_type, cfg)

    cleaned_explicit: dict[str, str] = {}
    if explicit_scope:
        for field, value in explicit_scope.items():
            if field not in SCOPE_FIELDS:
                raise ServiceError(f"Unknown scope field: {field}", 400, "scope")
            text = str(value or "").strip()
            if text:
                cleaned_explicit[field] = text

    batch = VoterImportBatch(
        import_type=import_type,
        filename=(filename or "upload")[:255],
        status=STATUS_PENDING if needs_approval else STATUS_APPROVED,
        submitted_by=user.id,
        submitted_at=_now(),
        clear_blanks=bool(clear_blanks),
        selected_fields_json=_encode(selected_fields) if selected_fields is not None else None,
        scope_confirmed=bool(scope_confirmed and cleaned_explicit),
        source_id=source_id,
        total_rows=rows_read,
    )
    if cleaned_explicit and scope_confirmed:
        batch.scope_json = _encode(cleaned_explicit)
    db.add(batch)
    db.flush()

    file_ids: list[str] = []
    seen_in_file: dict[str, int] = {}
    staging_rows: list[VoterImportRow] = []
    payloads_for_scope: list[dict[str, Any]] = []

    counts = {
        CLASS_NEW: 0,
        CLASS_MATCHED_CHANGED: 0,
        CLASS_MATCHED_UNCHANGED: 0,
        CLASS_DUPLICATE: 0,
        CLASS_INVALID: 0,
        CLASS_MISSING: 0,
    }

    prepared: list[tuple[int, dict[str, Any], str | None, str | None]] = []
    for offset, payload_row in mapped:
        voter_id_raw = payload_row.get("voter_id")
        if not voter_id_raw or not str(voter_id_raw).strip():
            prepared.append((offset, payload_row, None, "VoterId is required"))
            continue
        if not isinstance(voter_id_raw, str):
            voter_id_raw = str(voter_id_raw)
        try:
            voter_id = normalize_voter_id(voter_id_raw)
        except (AttributeError, TypeError, ValueError):
            prepared.append((offset, payload_row, None, "VoterId is invalid"))
            continue
        if not voter_id:
            prepared.append((offset, payload_row, None, "VoterId is required"))
            continue
        payload_row = {**payload_row, "voter_id": voter_id}
        if voter_id in seen_in_file:
            prepared.append(
                (
                    offset,
                    payload_row,
                    voter_id,
                    f"Duplicate VoterId {voter_id} earlier in this file (row {seen_in_file[voter_id]})",
                )
            )
            continue
        seen_in_file[voter_id] = offset
        file_ids.append(voter_id)
        prepared.append((offset, payload_row, voter_id, None))

    by_id = _load_voters_by_ids(db, file_ids)

    for offset, payload_row, voter_id, early_error in prepared:
        if early_error and voter_id and "Duplicate VoterId" in early_error:
            staging_rows.append(
                VoterImportRow(
                    batch_id=batch.id,
                    row_number=offset,
                    classification=CLASS_DUPLICATE,
                    voter_id=voter_id,
                    invalid_reason=early_error,
                    payload_json=_encode(payload_row),
                )
            )
            counts[CLASS_DUPLICATE] += 1
            continue
        if early_error:
            staging_rows.append(
                VoterImportRow(
                    batch_id=batch.id,
                    row_number=offset,
                    classification=CLASS_INVALID,
                    voter_id=voter_id,
                    invalid_reason=early_error,
                    payload_json=_encode(payload_row),
                )
            )
            counts[CLASS_INVALID] += 1
            continue

        assert voter_id is not None
        existing = by_id.get(voter_id)

        if import_type == TYPE_PARTIAL:
            if existing is None or existing.deleted_at is not None:
                staging_rows.append(
                    VoterImportRow(
                        batch_id=batch.id,
                        row_number=offset,
                        classification=CLASS_INVALID,
                        voter_id=voter_id,
                        invalid_reason=f"VoterId {voter_id} not found for partial update",
                        payload_json=_encode(payload_row),
                    )
                )
                counts[CLASS_INVALID] += 1
                continue
            before = snapshot_voter(existing)
            merged = _apply_partial_values(
                before,
                payload_row,
                selected=selected_fields,
                clear_blanks=clear_blanks,
            )
            parsed, err = _validate_write(merged)
            if err:
                staging_rows.append(
                    VoterImportRow(
                        batch_id=batch.id,
                        row_number=offset,
                        classification=CLASS_INVALID,
                        voter_id=voter_id,
                        invalid_reason=err,
                        payload_json=_encode(payload_row),
                        before_json=_encode(before),
                        before_revision=existing.revision,
                    )
                )
                counts[CLASS_INVALID] += 1
                continue
            assert parsed is not None
            after = {f: getattr(parsed, f) for f in DATA_FIELDS}
            diffs = _field_diff(
                before, after, fields=selected_fields, clear_blanks=clear_blanks
            )
            if selected_fields is not None:
                diffs = {k: v for k, v in diffs.items() if k in selected_fields}
            klass = CLASS_MATCHED_CHANGED if diffs else CLASS_MATCHED_UNCHANGED
            # Store only fields that will be written — never a full-row snapshot.
            apply_payload = _changed_payload(diffs) if diffs else {}
            staging_rows.append(
                VoterImportRow(
                    batch_id=batch.id,
                    row_number=offset,
                    classification=klass,
                    voter_id=voter_id,
                    payload_json=_encode(apply_payload),
                    before_json=_encode({f: before[f] for f in diffs} if diffs else {}),
                    diff_json=_encode(diffs) if diffs else None,
                    before_revision=existing.revision,
                )
            )
            counts[klass] += 1
            continue

        # FULL import
        payloads_for_scope.append(payload_row)
        if existing is not None and existing.deleted_at is None:
            before = snapshot_voter(existing)
            parsed, err = _validate_write(payload_row)
            if err:
                staging_rows.append(
                    VoterImportRow(
                        batch_id=batch.id,
                        row_number=offset,
                        classification=CLASS_INVALID,
                        voter_id=voter_id,
                        invalid_reason=err,
                        payload_json=_encode(payload_row),
                        before_json=_encode(before),
                        before_revision=existing.revision,
                    )
                )
                counts[CLASS_INVALID] += 1
                continue
            assert parsed is not None
            after = {f: getattr(parsed, f) for f in DATA_FIELDS}
            diffs = _field_diff(before, after, fields=None, clear_blanks=True)
            klass = CLASS_MATCHED_CHANGED if diffs else CLASS_MATCHED_UNCHANGED
            apply_payload = _changed_payload(diffs) if diffs else {}
            staging_rows.append(
                VoterImportRow(
                    batch_id=batch.id,
                    row_number=offset,
                    classification=klass,
                    voter_id=voter_id,
                    payload_json=_encode(apply_payload),
                    before_json=_encode({f: before[f] for f in diffs} if diffs else {}),
                    diff_json=_encode(diffs) if diffs else None,
                    before_revision=existing.revision,
                )
            )
            counts[klass] += 1
            continue

        if existing is not None and is_unrecoverable_soft_delete(existing):
            staging_rows.append(
                VoterImportRow(
                    batch_id=batch.id,
                    row_number=offset,
                    classification=CLASS_INVALID,
                    voter_id=voter_id,
                    invalid_reason=(
                        f"VoterId {voter_id} belongs to a deleted record whose details were "
                        "removed and cannot be restored; permanently delete it first"
                    ),
                    payload_json=_encode(payload_row),
                )
            )
            counts[CLASS_INVALID] += 1
            continue

        parsed, err = _validate_write(payload_row)
        if err:
            staging_rows.append(
                VoterImportRow(
                    batch_id=batch.id,
                    row_number=offset,
                    classification=CLASS_INVALID,
                    voter_id=voter_id,
                    invalid_reason=err,
                    payload_json=_encode(payload_row),
                )
            )
            counts[CLASS_INVALID] += 1
            continue
        assert parsed is not None
        after = {f: getattr(parsed, f) for f in DATA_FIELDS}
        # Creates need the full validated row.
        staging_rows.append(
            VoterImportRow(
                batch_id=batch.id,
                row_number=offset,
                classification=CLASS_NEW,
                voter_id=voter_id,
                payload_json=_encode(after),
                before_json=None,
                before_revision=None,
            )
        )
        counts[CLASS_NEW] += 1

    # Missing voters only when scope is explicit + confirmed (never from blank-tolerant inference alone).
    if import_type == TYPE_FULL:
        inferred = _infer_scope(payloads_for_scope)
        if cleaned_explicit and scope_confirmed:
            scope = cleaned_explicit
            batch.scope_json = _encode(scope)
            batch.scope_confirmed = True
            stmt = select(Voter).where(Voter.deleted_at.is_(None))
            for field, value in scope.items():
                stmt = stmt.where(getattr(Voter, field) == value)
            for voter in db.scalars(stmt).all():
                if voter.voter_id in seen_in_file:
                    continue
                staging_rows.append(
                    VoterImportRow(
                        batch_id=batch.id,
                        row_number=0,
                        classification=CLASS_MISSING,
                        voter_id=voter.voter_id,
                        payload_json=_encode({}),
                        before_json=_encode({"deleted_at": None}),
                        before_revision=voter.revision,
                        invalid_reason="Present in confirmed scope but missing from import file",
                    )
                )
                counts[CLASS_MISSING] += 1
        elif inferred and not batch.scope_json:
            # Store inferred scope for display only; mark_missing_inactive requires confirmation.
            batch.scope_json = _encode(inferred)
            batch.scope_confirmed = False

    batch.count_new = counts[CLASS_NEW]
    batch.count_matched_changed = counts[CLASS_MATCHED_CHANGED]
    batch.count_matched_unchanged = counts[CLASS_MATCHED_UNCHANGED]
    batch.count_duplicate = counts[CLASS_DUPLICATE]
    batch.count_invalid = counts[CLASS_INVALID]
    batch.count_missing = counts[CLASS_MISSING]

    db.add_all(staging_rows)
    db.flush()

    if not needs_approval:
        _auto_approve_rows(db, batch)
        db.flush()
        # Auto-commit when approval is not required so row_decision is applied.
        _apply_commit_rows(db, batch, actor=user)
        batch.status = STATUS_COMMITTED
        batch.committed_at = _now()
        batch.committed_by = user.id
        batch.reviewed_by = user.id
        batch.reviewed_at = batch.committed_at
        _audit("auto_commit", user, batch)

    db.commit()
    db.refresh(batch)
    _audit("stage", user, batch, rows=rows_read)
    return batch


def set_row_decision(
    db: Session, batch_id: int, row_id: int, user: User, decision: str
) -> VoterImportRow:
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    if decision not in {ROW_APPROVED, ROW_REJECTED}:
        raise ServiceError("row_decision must be approved or rejected", 400, "row_decision")
    # Ensure batch is still pending (race-safe).
    locked = db.execute(
        update(VoterImportBatch)
        .where(VoterImportBatch.id == batch.id, VoterImportBatch.status == STATUS_PENDING)
        .values(status=STATUS_PENDING)  # no-op write to detect concurrent transition
    )
    if locked.rowcount != 1:
        raise ServiceError(NOT_PENDING, 409, "status")
    row = db.get(VoterImportRow, row_id)
    if row is None or row.batch_id != batch.id:
        raise ServiceError("Import row not found", 404)
    if row.classification in {CLASS_INVALID, CLASS_DUPLICATE}:
        raise ServiceError("Invalid or duplicate rows cannot be approved", 400, "row_decision")
    row.row_decision = decision
    db.commit()
    db.refresh(row)
    _audit("row_decision", user, batch, row_id=row.id, decision=decision)
    return row


def approve_batch(
    db: Session,
    batch_id: int,
    user: User,
    *,
    review_note: str = "",
    mark_missing_inactive: bool = False,
) -> VoterImportBatch:
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    note = (review_note or "").strip()
    if len(note) > REVIEW_NOTE_MAX:
        raise ServiceError(
            f"Review note must be at most {REVIEW_NOTE_MAX} characters",
            400,
            "review_note",
        )
    if mark_missing_inactive and not (batch.scope_confirmed and batch.scope_json):
        raise ServiceError(
            "Confirm an explicit import scope before marking missing voters inactive",
            400,
            "mark_missing_inactive",
        )
    now = _now()
    batch = _transition_batch(
        db,
        batch_id,
        from_status=STATUS_PENDING,
        values={
            "status": STATUS_APPROVED,
            "reviewed_by": user.id,
            "reviewed_at": now,
            "review_note": note or None,
            "mark_missing_inactive": bool(mark_missing_inactive),
        },
        conflict_message=NOT_PENDING,
    )
    _auto_approve_rows(db, batch)
    db.commit()
    db.refresh(batch)
    _audit("approve", user, batch)
    return batch


def reject_batch(
    db: Session, batch_id: int, user: User, *, review_note: str
) -> VoterImportBatch:
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    note = (review_note or "").strip()
    if not note:
        raise ServiceError("A rejection reason is required", 400, "review_note")
    if len(note) > REVIEW_NOTE_MAX:
        raise ServiceError(
            f"Rejection reason must be at most {REVIEW_NOTE_MAX} characters",
            400,
            "review_note",
        )
    now = _now()
    batch = _transition_batch(
        db,
        batch_id,
        from_status=STATUS_PENDING,
        values={
            "status": STATUS_REJECTED,
            "reviewed_by": user.id,
            "reviewed_at": now,
            "review_note": note,
        },
        conflict_message=NOT_PENDING,
    )
    db.commit()
    db.refresh(batch)
    _audit("reject", user, batch)
    return batch


def _before_matches(voter: Voter, before: dict[str, Any], before_revision: int | None) -> bool:
    if before_revision is not None and voter.revision != before_revision:
        return False
    for field, expected in before.items():
        if field == "deleted_at":
            continue
        if getattr(voter, field, None) != expected:
            return False
    return True


def _apply_field_updates(voter: Voter, payload: dict[str, Any], source_id: str | None) -> None:
    for field, value in payload.items():
        if field == "voter_id" or field not in DATA_FIELDS:
            continue
        setattr(voter, field, value)
    voter.updated_at = _now()
    voter.source_id = source_id


def _create_voter_from_payload(
    db: Session, *, voter_id: str, payload: dict[str, Any], source_id: str | None
) -> Voter:
    now = _now()
    voter = Voter(voter_id=voter_id, revision=0)
    db.add(voter)
    voter.created_at = now
    voter.updated_at = now
    voter.source_id = source_id
    voter.deleted_at = None
    voter.hard_deleted_at = None
    for field in DATA_FIELDS:
        setattr(voter, field, payload.get(field))
    voter.revision = allocate_revision(db)
    return voter


def _apply_commit_rows(db: Session, batch: VoterImportBatch, *, actor: User) -> int:
    """Apply approved rows. Returns number of conflicts. Mutates row decisions in place."""
    rows = list(
        db.scalars(select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)).all()
    )
    conflicts = 0
    for row in rows:
        if row.row_decision != ROW_APPROVED:
            continue
        if row.classification not in APPLY_CLASSES.union({CLASS_MISSING}):
            continue

        if row.classification == CLASS_MISSING:
            if not batch.mark_missing_inactive or not row.voter_id:
                row.row_decision = ROW_SKIPPED
                continue
            if not (batch.scope_confirmed and batch.scope_json):
                row.row_decision = ROW_SKIPPED
                row.invalid_reason = "Missing-inactive skipped: scope not confirmed"
                continue
            voter = db.get(Voter, row.voter_id)
            if voter is None or voter.deleted_at is not None:
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = "Voter missing or already inactive at commit"
                conflicts += 1
                continue
            before = _decode_json(row.before_json)
            if not _before_matches(voter, before, row.before_revision):
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = "Voter changed since staging; re-stage or review"
                conflicts += 1
                continue
            soft_delete_voter(db, voter, batch.source_id or "import", _now())
            voter.revision = allocate_revision(db)
            row.applied_revision = voter.revision
            continue

        payload = _decode_json(row.payload_json)
        if row.classification == CLASS_NEW:
            voter_id = normalize_voter_id(row.voter_id or payload.get("voter_id") or "")
            existing = db.get(Voter, voter_id)
            if existing is not None and existing.deleted_at is None:
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = "VoterId already exists at commit"
                conflicts += 1
                continue
            if existing is not None and is_unrecoverable_soft_delete(existing):
                row.row_decision = ROW_CONFLICT
                row.invalid_reason = "VoterId is an unrestorable tombstone"
                conflicts += 1
                continue
            voter = _create_voter_from_payload(
                db, voter_id=voter_id, payload=payload, source_id=batch.source_id
            )
            row.applied_revision = voter.revision
            continue

        # matched_changed: write only payload fields with optimistic concurrency.
        if not row.voter_id:
            row.row_decision = ROW_CONFLICT
            row.invalid_reason = "Missing voter_id"
            conflicts += 1
            continue
        voter = db.get(Voter, row.voter_id)
        if voter is None or voter.deleted_at is not None:
            row.row_decision = ROW_CONFLICT
            row.invalid_reason = "Voter missing or inactive at commit"
            conflicts += 1
            continue
        before = _decode_json(row.before_json)
        if not _before_matches(voter, before, row.before_revision):
            row.row_decision = ROW_CONFLICT
            row.invalid_reason = "Voter changed since staging; re-stage or review"
            conflicts += 1
            continue
        if not payload:
            row.row_decision = ROW_SKIPPED
            continue
        _apply_field_updates(voter, payload, batch.source_id)
        voter.revision = allocate_revision(db)
        row.applied_revision = voter.revision

    batch.count_conflict = conflicts
    return conflicts


def commit_batch(db: Session, batch_id: int, user: User) -> VoterImportBatch:
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    now = _now()
    batch = _transition_batch(
        db,
        batch_id,
        from_status=STATUS_APPROVED,
        values={
            "status": STATUS_COMMITTED,
            "committed_at": now,
            "committed_by": user.id,
        },
        conflict_message=NOT_APPROVED,
    )
    try:
        _apply_commit_rows(db, batch, actor=user)
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(batch)
    _audit("commit", user, batch, conflicts=batch.count_conflict)
    return batch


def rollback_batch(
    db: Session, batch_id: int, user: User, *, review_note: str = ""
) -> VoterImportBatch:
    if not can_rollback_import(user):
        raise ServiceError("Super Admin role required to roll back imports", 403)
    note = (review_note or "").strip()
    if len(note) > REVIEW_NOTE_MAX:
        raise ServiceError(
            f"Review note must be at most {REVIEW_NOTE_MAX} characters",
            400,
            "review_note",
        )
    now = _now()
    prior_note_batch = get_batch(db, batch_id)
    prior = prior_note_batch.review_note or ""
    new_note = f"{prior}\nRollback: {note}".strip() if note and prior else (
        f"Rollback: {note}" if note else prior or None
    )
    batch = _transition_batch(
        db,
        batch_id,
        from_status=STATUS_COMMITTED,
        values={
            "status": STATUS_ROLLED_BACK,
            "rolled_back_at": now,
            "rolled_back_by": user.id,
            "review_note": new_note,
        },
        conflict_message=NOT_COMMITTED,
    )

    rows = list(
        db.scalars(
            select(VoterImportRow).where(
                VoterImportRow.batch_id == batch.id,
                VoterImportRow.row_decision == ROW_APPROVED,
                VoterImportRow.applied_revision.is_not(None),
            )
        ).all()
    )
    skipped = 0
    try:
        for row in rows:
            if not row.voter_id or row.applied_revision is None:
                continue
            voter = db.get(Voter, row.voter_id)
            if voter is None:
                skipped += 1
                row.invalid_reason = (row.invalid_reason or "") + "; rollback skipped: voter gone"
                continue
            # Skip if edited after this batch applied the change.
            if voter.revision != row.applied_revision:
                skipped += 1
                row.invalid_reason = (
                    (row.invalid_reason or "")
                    + "; rollback skipped: voter edited after commit"
                ).lstrip("; ")
                continue

            if row.classification == CLASS_NEW:
                if voter.deleted_at is None:
                    soft_delete_voter(db, voter, batch.source_id or "import-rollback", _now())
                    voter.revision = allocate_revision(db)
                continue

            if row.classification == CLASS_MISSING:
                # Only undelete if this commit soft-deleted them (applied_revision set above).
                if voter.deleted_at is None:
                    skipped += 1
                    continue
                voter.deleted_at = None
                voter.updated_at = _now()
                voter.revision = allocate_revision(db)
                continue

            if row.classification == CLASS_MATCHED_CHANGED:
                before = _decode_json(row.before_json)
                # Restore only fields this batch changed.
                for field, value in before.items():
                    if field in DATA_FIELDS and field != "voter_id":
                        setattr(voter, field, value)
                voter.updated_at = _now()
                voter.revision = allocate_revision(db)

        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(batch)
    _audit("rollback", user, batch, skipped=skipped)
    return batch


def batch_summary(batch: VoterImportBatch) -> dict[str, Any]:
    return {
        "id": batch.id,
        "import_type": batch.import_type,
        "filename": batch.filename,
        "status": batch.status,
        "submitted_by": batch.submitted_by,
        "submitted_at": batch.submitted_at,
        "reviewed_by": batch.reviewed_by,
        "reviewed_at": batch.reviewed_at,
        "review_note": batch.review_note,
        "committed_at": batch.committed_at,
        "committed_by": batch.committed_by,
        "rolled_back_at": batch.rolled_back_at,
        "rolled_back_by": batch.rolled_back_by,
        "clear_blanks": batch.clear_blanks,
        "selected_fields": selected_fields_list(batch),
        "mark_missing_inactive": batch.mark_missing_inactive,
        "scope": _decode_json(batch.scope_json) if batch.scope_json else {},
        "scope_confirmed": batch.scope_confirmed,
        "total_rows": batch.total_rows,
        "count_new": batch.count_new,
        "count_matched_changed": batch.count_matched_changed,
        "count_matched_unchanged": batch.count_matched_unchanged,
        "count_duplicate": batch.count_duplicate,
        "count_invalid": batch.count_invalid,
        "count_missing": batch.count_missing,
        "count_conflict": batch.count_conflict,
    }
