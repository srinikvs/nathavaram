"""Staged Full/Partial voter imports with Manager/Admin approval.

Upload parses into staging tables only. Production ``voters`` change on commit
(one transaction). Rollback restores stored before-values (admin only).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Iterable

from pydantic import ValidationError
from sqlalchemy import select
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
    is_admin,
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

SCOPE_FIELDS = ("village", "booth", "ward", "panchayath", "mandal", "constituency")
APPLY_CLASSES = frozenset({CLASS_NEW, CLASS_MATCHED_CHANGED})
REVIEW_NOTE_MAX = 2000
SELF_APPROVE_MESSAGE = "You cannot approve or commit your own import batch"
NOT_PENDING = "Only a pending import can be reviewed"
NOT_APPROVED = "Only an approved import can be committed"
NOT_COMMITTED = "Only a committed import can be rolled back"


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
    stmt = select(VoterImportBatch)
    if not can_review_imports(user):
        stmt = stmt.where(VoterImportBatch.submitted_by == user.id)
    if status:
        stmt = stmt.where(VoterImportBatch.status == status)
    rows = list(
        db.scalars(stmt.order_by(VoterImportBatch.id.desc())).all()
    )
    total = len(rows)
    page_size = min(max(1, page_size), 100)
    page = max(1, page)
    start = (page - 1) * page_size
    return rows[start : start + page_size], total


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
    """Common non-blank village/booth/ward/... values across file rows."""
    if not payloads:
        return {}
    scope: dict[str, str] = {}
    for field in SCOPE_FIELDS:
        values = {
            str(p.get(field) or "").strip()
            for p in payloads
            if str(p.get(field) or "").strip()
        }
        if len(values) == 1:
            scope[field] = next(iter(values))
    return scope


def _field_diff(
    before: dict[str, Any] | None,
    after: dict[str, Any],
    *,
    fields: list[str] | None,
    clear_blanks: bool,
) -> dict[str, dict[str, Any]]:
    """field → {existing, imported} for values that would change."""
    watch = fields or list(DATA_FIELDS)
    before = before or {}
    diffs: dict[str, dict[str, Any]] = {}
    for field in watch:
        if field == "voter_id":
            continue
        if field not in after and fields is not None:
            continue
        imported = after.get(field)
        blank = imported is None or imported == ""
        # Blank does not overwrite unless clear_blanks (partial rule; full always writes).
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
    """Merge incoming into existing for partial imports."""
    out = dict(existing)
    keys = selected if selected is not None else [f for f in DATA_FIELDS if f != "voter_id"]
    for field in keys:
        if field == "voter_id":
            continue
        if field not in incoming and selected is not None:
            continue
        if field not in incoming:
            continue
        value = incoming[field]
        blank = value is None or value == ""
        if blank and not clear_blanks:
            continue
        out[field] = value
    return out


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
    settings: Settings | None = None,
) -> VoterImportBatch:
    ensure_can_upload(user)
    if import_type not in TYPES:
        raise ServiceError("import_type must be full or partial", 400, "import_type")
    if import_type == TYPE_FULL and selected_fields:
        raise ServiceError("selected_fields is only valid for partial imports", 400, "selected_fields")
    if selected_fields:
        bad = [f for f in selected_fields if f not in DATA_FIELDS or f == "voter_id"]
        if bad:
            raise ServiceError(f"Unknown selected fields: {', '.join(bad)}", 400, "selected_fields")

    headers, raw_rows, label = _read_upload(filename, payload)
    mapped, rows_read = _parse_table(headers, raw_rows, label)
    if rows_read == 0:
        raise ImportRejected(f"{label} has no data rows")

    cfg = settings or load_settings()
    needs_approval = approval_required(import_type, cfg)

    batch = VoterImportBatch(
        import_type=import_type,
        filename=(filename or "upload")[:255],
        status=STATUS_PENDING if needs_approval else STATUS_APPROVED,
        submitted_by=user.id,
        submitted_at=_now(),
        clear_blanks=bool(clear_blanks),
        selected_fields_json=_encode(selected_fields) if selected_fields else None,
        source_id=source_id,
        total_rows=rows_read,
    )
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

    # First pass: validate + detect in-file duplicates.
    prepared: list[tuple[int, dict[str, Any], str | None, str | None]] = []
    for offset, payload_row in mapped:
        voter_id_raw = payload_row.get("voter_id")
        if not voter_id_raw:
            prepared.append((offset, payload_row, None, "VoterId is required"))
            continue
        try:
            voter_id = normalize_voter_id(str(voter_id_raw))
        except Exception:
            prepared.append((offset, payload_row, None, "VoterId is invalid"))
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

    existing_rows = list(
        db.scalars(select(Voter).where(Voter.voter_id.in_(file_ids))).all()
    ) if file_ids else []
    by_id = {row.voter_id: row for row in existing_rows}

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
                    )
                )
                counts[CLASS_INVALID] += 1
                continue
            assert parsed is not None
            after = {f: getattr(parsed, f) for f in DATA_FIELDS}
            diffs = _field_diff(
                before, after, fields=selected_fields, clear_blanks=clear_blanks
            )
            # Also include only selected-field diffs for display
            if selected_fields is not None:
                diffs = {k: v for k, v in diffs.items() if k in selected_fields}
            klass = CLASS_MATCHED_CHANGED if diffs else CLASS_MATCHED_UNCHANGED
            staging_rows.append(
                VoterImportRow(
                    batch_id=batch.id,
                    row_number=offset,
                    classification=klass,
                    voter_id=voter_id,
                    payload_json=_encode(after),
                    before_json=_encode(before),
                    diff_json=_encode(diffs) if diffs else None,
                )
            )
            counts[klass] += 1
            continue

        # FULL import
        payloads_for_scope.append(payload_row)
        if existing is not None and existing.deleted_at is None:
            before = snapshot_voter(existing)
            # Full update: blanks from file can clear optional fields via VoterWrite defaults.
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
                    )
                )
                counts[CLASS_INVALID] += 1
                continue
            assert parsed is not None
            after = {f: getattr(parsed, f) for f in DATA_FIELDS}
            diffs = _field_diff(before, after, fields=None, clear_blanks=True)
            klass = CLASS_MATCHED_CHANGED if diffs else CLASS_MATCHED_UNCHANGED
            staging_rows.append(
                VoterImportRow(
                    batch_id=batch.id,
                    row_number=offset,
                    classification=klass,
                    voter_id=voter_id,
                    payload_json=_encode(after),
                    before_json=_encode(before),
                    diff_json=_encode(diffs) if diffs else None,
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
        before = snapshot_voter(existing) if existing is not None else None
        staging_rows.append(
            VoterImportRow(
                batch_id=batch.id,
                row_number=offset,
                classification=CLASS_NEW,
                voter_id=voter_id,
                payload_json=_encode(after),
                before_json=_encode(before) if before else None,
            )
        )
        counts[CLASS_NEW] += 1

    # Missing active voters in inferred scope (full only).
    scope: dict[str, str] = {}
    if import_type == TYPE_FULL:
        scope = _infer_scope(payloads_for_scope)
        batch.scope_json = _encode(scope) if scope else None
        if scope:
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
                        before_json=_encode(snapshot_voter(voter)),
                        invalid_reason="Present in database scope but missing from import file",
                    )
                )
                counts[CLASS_MISSING] += 1

    batch.count_new = counts[CLASS_NEW]
    batch.count_matched_changed = counts[CLASS_MATCHED_CHANGED]
    batch.count_matched_unchanged = counts[CLASS_MATCHED_UNCHANGED]
    batch.count_duplicate = counts[CLASS_DUPLICATE]
    batch.count_invalid = counts[CLASS_INVALID]
    batch.count_missing = counts[CLASS_MISSING]

    db.add_all(staging_rows)
    db.commit()
    db.refresh(batch)
    return batch


def set_row_decision(
    db: Session, batch_id: int, row_id: int, user: User, decision: str
) -> VoterImportRow:
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    if batch.status != STATUS_PENDING:
        raise ServiceError(NOT_PENDING, 409, "status")
    if decision not in {ROW_APPROVED, ROW_REJECTED}:
        raise ServiceError("row_decision must be approved or rejected", 400, "row_decision")
    row = db.get(VoterImportRow, row_id)
    if row is None or row.batch_id != batch.id:
        raise ServiceError("Import row not found", 404)
    if row.classification in {CLASS_INVALID, CLASS_DUPLICATE}:
        raise ServiceError("Invalid or duplicate rows cannot be approved", 400, "row_decision")
    row.row_decision = decision
    db.commit()
    db.refresh(row)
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
    if batch.status != STATUS_PENDING:
        raise ServiceError(NOT_PENDING, 409, "status")
    note = (review_note or "").strip()
    if len(note) > REVIEW_NOTE_MAX:
        raise ServiceError(
            f"Review note must be at most {REVIEW_NOTE_MAX} characters",
            400,
            "review_note",
        )
    batch.status = STATUS_APPROVED
    batch.reviewed_by = user.id
    batch.reviewed_at = _now()
    batch.review_note = note or None
    batch.mark_missing_inactive = bool(mark_missing_inactive)
    # Default: approve actionable rows that have no per-row decision yet.
    for row in db.scalars(
        select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)
    ).all():
        if row.row_decision is not None:
            continue
        if row.classification in APPLY_CLASSES or (
            row.classification == CLASS_MISSING and batch.mark_missing_inactive
        ):
            row.row_decision = ROW_APPROVED
        elif row.classification in {
            CLASS_MATCHED_UNCHANGED,
            CLASS_INVALID,
            CLASS_DUPLICATE,
            CLASS_MISSING,
        }:
            row.row_decision = ROW_REJECTED if row.classification in {
                CLASS_INVALID, CLASS_DUPLICATE
            } else None
    db.commit()
    db.refresh(batch)
    return batch


def reject_batch(
    db: Session, batch_id: int, user: User, *, review_note: str
) -> VoterImportBatch:
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    if batch.status != STATUS_PENDING:
        raise ServiceError(NOT_PENDING, 409, "status")
    note = (review_note or "").strip()
    if not note:
        raise ServiceError("A rejection reason is required", 400, "review_note")
    if len(note) > REVIEW_NOTE_MAX:
        raise ServiceError(
            f"Rejection reason must be at most {REVIEW_NOTE_MAX} characters",
            400,
            "review_note",
        )
    batch.status = STATUS_REJECTED
    batch.reviewed_by = user.id
    batch.reviewed_at = _now()
    batch.review_note = note
    db.commit()
    db.refresh(batch)
    return batch


def _write_voter_from_payload(
    db: Session,
    *,
    voter_id: str,
    payload: dict[str, Any],
    source_id: str | None,
    existing: Voter | None,
) -> Voter:
    now = _now()
    if existing is None:
        voter = Voter(voter_id=voter_id, revision=0)
        db.add(voter)
        voter.created_at = now
    else:
        voter = existing
    voter.updated_at = now
    voter.source_id = source_id
    voter.deleted_at = None
    voter.hard_deleted_at = None
    for field in DATA_FIELDS:
        setattr(voter, field, payload.get(field))
    voter.revision = allocate_revision(db)
    return voter


def commit_batch(db: Session, batch_id: int, user: User) -> VoterImportBatch:
    batch = get_batch(db, batch_id)
    ensure_can_review(user, batch)
    if batch.status != STATUS_APPROVED:
        raise ServiceError(NOT_APPROVED, 409, "status")

    rows = list(
        db.scalars(select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)).all()
    )
    apply_rows = [
        row
        for row in rows
        if row.row_decision == ROW_APPROVED
        and row.classification in APPLY_CLASSES.union({CLASS_MISSING})
    ]

    try:
        for row in apply_rows:
            if row.classification == CLASS_MISSING:
                if not batch.mark_missing_inactive or not row.voter_id:
                    continue
                voter = db.get(Voter, row.voter_id)
                if voter is None or voter.deleted_at is not None:
                    continue
                soft_delete_voter(db, voter, batch.source_id or "import", _now())
                voter.revision = allocate_revision(db)
                continue

            payload = _decode_json(row.payload_json)
            voter_id = normalize_voter_id(row.voter_id or payload.get("voter_id") or "")
            existing = db.get(Voter, voter_id)
            _write_voter_from_payload(
                db,
                voter_id=voter_id,
                payload=payload,
                source_id=batch.source_id,
                existing=existing,
            )

        batch.status = STATUS_COMMITTED
        batch.committed_at = _now()
        batch.committed_by = user.id
        db.commit()
    except Exception:
        db.rollback()
        raise

    db.refresh(batch)
    return batch


def rollback_batch(
    db: Session, batch_id: int, user: User, *, review_note: str = ""
) -> VoterImportBatch:
    if not can_rollback_import(user):
        raise ServiceError("Super Admin role required to roll back imports", 403)
    batch = get_batch(db, batch_id)
    if batch.status != STATUS_COMMITTED:
        raise ServiceError(NOT_COMMITTED, 409, "status")
    note = (review_note or "").strip()
    if len(note) > REVIEW_NOTE_MAX:
        raise ServiceError(
            f"Review note must be at most {REVIEW_NOTE_MAX} characters",
            400,
            "review_note",
        )

    rows = list(
        db.scalars(
            select(VoterImportRow).where(
                VoterImportRow.batch_id == batch.id,
                VoterImportRow.row_decision == ROW_APPROVED,
            )
        ).all()
    )
    try:
        for row in rows:
            if row.classification == CLASS_NEW:
                # New rows created by this import: soft-delete (never hard-delete).
                if not row.voter_id:
                    continue
                voter = db.get(Voter, row.voter_id)
                if voter is None:
                    continue
                if voter.deleted_at is None:
                    soft_delete_voter(db, voter, batch.source_id or "import-rollback", _now())
                    voter.revision = allocate_revision(db)
                continue
            if row.classification == CLASS_MISSING:
                # Restore previously soft-deleted missing voters.
                before = _decode_json(row.before_json)
                if not row.voter_id:
                    continue
                voter = db.get(Voter, row.voter_id)
                if voter is None:
                    continue
                for field in DATA_FIELDS:
                    setattr(voter, field, before.get(field))
                voter.deleted_at = None
                voter.updated_at = _now()
                voter.revision = allocate_revision(db)
                continue
            if row.classification == CLASS_MATCHED_CHANGED:
                before = _decode_json(row.before_json)
                if not row.voter_id:
                    continue
                voter = db.get(Voter, row.voter_id)
                if voter is None:
                    continue
                for field in DATA_FIELDS:
                    setattr(voter, field, before.get(field))
                voter.updated_at = _now()
                voter.revision = allocate_revision(db)

        batch.status = STATUS_ROLLED_BACK
        batch.rolled_back_at = _now()
        batch.rolled_back_by = user.id
        if note:
            prior = batch.review_note or ""
            batch.review_note = f"{prior}\nRollback: {note}".strip() if prior else f"Rollback: {note}"
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(batch)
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
        "total_rows": batch.total_rows,
        "count_new": batch.count_new,
        "count_matched_changed": batch.count_matched_changed,
        "count_matched_unchanged": batch.count_matched_unchanged,
        "count_duplicate": batch.count_duplicate,
        "count_invalid": batch.count_invalid,
        "count_missing": batch.count_missing,
    }
