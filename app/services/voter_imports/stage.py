"""Stage Full/Partial uploads into import batch + rows."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, load_settings
from app.constants import DATA_FIELDS
from app.errors import ServiceError
from app.models import User, Voter, VoterImportBatch, VoterImportRow
from app.permissions import can_review_imports
from app.services.impex import ImportRejected
from app.services.voters import is_unrecoverable_soft_delete, normalize_voter_id
from app.services.voter_imports.constants import (
    CLASS_DELETED_EXISTING,
    CLASS_DUPLICATE,
    CLASS_INVALID,
    CLASS_MATCHED_CHANGED,
    CLASS_MATCHED_UNCHANGED,
    CLASS_MISSING,
    CLASS_NEW,
    REASON_DUPLICATE,
    REASON_HARD_DELETED,
    REASON_INVALID_FIELD,
    REASON_MISSING_FROM_SCOPE,
    REASON_NOT_FOUND,
    REASON_SOFT_DELETED,
    REASON_UNRESTORABLE,
    REASON_VALIDATION,
    REASON_VOTER_INVALID,
    REASON_VOTER_REQUIRED,
    SCOPE_FIELD_MAX_LEN,
    SCOPE_FIELDS,
    STATUS_APPROVED,
    STATUS_COMMITTED,
    STATUS_FAILED,
    STATUS_PENDING,
    TYPE_FULL,
    TYPE_PARTIAL,
    TYPES,
    hash_voter_id_for_import,
)
from app.validation import dump_dt
from app.services.voter_imports.parse import (
    apply_merge_values,
    changed_payload,
    field_diff,
    infer_scope,
    parse_table,
    read_upload,
    validate_write,
)
from app.services.voter_imports.queries import approval_required, ensure_can_upload
from app.services.voter_imports.util import (
    audit,
    encode,
    load_voters_by_ids,
    now,
    snapshot_voter,
)


def _minimal_error_row(
    *,
    batch_id: int,
    offset: int,
    classification: str,
    voter_id: str | None,
    reason_code: str,
) -> VoterImportRow:
    """INVALID/DUPLICATE: reason code + row number + truncated id only (no full snapshots/EPICs)."""
    return VoterImportRow(
        batch_id=batch_id,
        row_number=offset,
        classification=classification,
        voter_id=hash_voter_id_for_import(voter_id),
        invalid_reason=reason_code,
        payload_json=encode({}),
        before_json=None,
        diff_json=None,
    )


def _invalid_field_reason(err: str | None) -> str:
    """Attach a display field label to invalid_field when validate_write names one."""
    if not err:
        return REASON_INVALID_FIELD
    display = err.split(":", 1)[0].strip() if ":" in err else None
    return f"{REASON_INVALID_FIELD}:{display}" if display else REASON_INVALID_FIELD


def _prepare_ids(
    mapped: list[tuple[int, dict[str, Any]]],
) -> tuple[list[tuple[int, dict[str, Any], str | None, str | None]], list[str], dict[str, int]]:
    prepared: list[tuple[int, dict[str, Any], str | None, str | None]] = []
    file_ids: list[str] = []
    seen_in_file: dict[str, int] = {}
    for offset, payload_row in mapped:
        voter_id_raw = payload_row.get("voter_id")
        if not voter_id_raw or not str(voter_id_raw).strip():
            prepared.append((offset, payload_row, None, REASON_VOTER_REQUIRED))
            continue
        if not isinstance(voter_id_raw, str):
            voter_id_raw = str(voter_id_raw)
        try:
            voter_id = normalize_voter_id(voter_id_raw)
        except (AttributeError, TypeError, ValueError):
            prepared.append((offset, payload_row, None, REASON_VOTER_INVALID))
            continue
        if not voter_id:
            prepared.append((offset, payload_row, None, REASON_VOTER_REQUIRED))
            continue
        payload_row = {**payload_row, "voter_id": voter_id}
        if voter_id in seen_in_file:
            # Code only — earlier row number is in row_number of the first occurrence.
            prepared.append((offset, payload_row, voter_id, REASON_DUPLICATE))
            continue
        seen_in_file[voter_id] = offset
        file_ids.append(voter_id)
        prepared.append((offset, payload_row, voter_id, None))
    return prepared, file_ids, seen_in_file


def _classify_update(
    *,
    batch_id: int,
    offset: int,
    voter_id: str,
    payload_row: dict[str, Any],
    before: dict[str, Any],
    before_revision: int,
    selected_fields: list[str] | None,
    clear_blanks: bool,
) -> tuple[VoterImportRow, str]:
    supplied = set(payload_row.keys()) - {"voter_id"}
    if selected_fields is not None:
        supplied = set(selected_fields) & set(payload_row.keys())
    merged = apply_merge_values(
        before,
        payload_row,
        selected=selected_fields,
        clear_blanks=clear_blanks,
        supplied_keys=supplied,
    )
    parsed, err = validate_write(merged)
    if err:
        return (
            _minimal_error_row(
                batch_id=batch_id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                reason_code=_invalid_field_reason(err),
            ),
            CLASS_INVALID,
        )
    if parsed is None:
        return (
            _minimal_error_row(
                batch_id=batch_id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                reason_code=REASON_VALIDATION,
            ),
            CLASS_INVALID,
        )
    after = {f: getattr(parsed, f) for f in DATA_FIELDS}
    diffs = field_diff(
        before,
        after,
        fields=selected_fields,
        clear_blanks=clear_blanks,
        supplied_keys=supplied,
    )
    if diffs is None:
        return (
            _minimal_error_row(
                batch_id=batch_id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                reason_code=REASON_VALIDATION,
            ),
            CLASS_INVALID,
        )
    if selected_fields is not None:
        diffs = {k: v for k, v in diffs.items() if k in selected_fields}
    klass = CLASS_MATCHED_CHANGED if diffs else CLASS_MATCHED_UNCHANGED
    apply_payload = changed_payload(diffs) if diffs else {}
    return (
        VoterImportRow(
            batch_id=batch_id,
            row_number=offset,
            classification=klass,
            voter_id=voter_id,
            payload_json=encode(apply_payload),
            before_json=encode({f: before[f] for f in diffs} if diffs else {}),
            diff_json=encode(diffs) if diffs else None,
            before_revision=before_revision,
        ),
        klass,
    )


def _classify_partial(
    *,
    batch_id: int,
    offset: int,
    voter_id: str,
    payload_row: dict[str, Any],
    existing: Voter | None,
    selected_fields: list[str] | None,
    clear_blanks: bool,
) -> tuple[VoterImportRow, str]:
    # Match get_active(): soft-/hard-deleted look like not found to non-reviewers.
    if existing is None or existing.deleted_at is not None:
        if existing is None:
            code = REASON_NOT_FOUND
        elif existing.hard_deleted_at is not None or is_unrecoverable_soft_delete(existing):
            code = REASON_HARD_DELETED
        else:
            code = REASON_SOFT_DELETED
        return (
            _minimal_error_row(
                batch_id=batch_id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                reason_code=code,
            ),
            CLASS_INVALID,
        )
    return _classify_update(
        batch_id=batch_id,
        offset=offset,
        voter_id=voter_id,
        payload_row=payload_row,
        before=snapshot_voter(existing),
        before_revision=existing.revision,
        selected_fields=selected_fields,
        clear_blanks=clear_blanks,
    )


def _classify_soft_deleted_restore(
    *,
    batch_id: int,
    offset: int,
    voter_id: str,
    payload_row: dict[str, Any],
    existing: Voter,
    clear_blanks: bool,
) -> tuple[VoterImportRow, str]:
    """Soft-deleted Full row: merge in memory; store minimal before_json only."""
    supplied = set(payload_row.keys()) - {"voter_id"}
    before = snapshot_voter(existing)
    merged = apply_merge_values(
        before,
        payload_row,
        selected=None,
        clear_blanks=clear_blanks,
        supplied_keys=supplied,
    )
    parsed, err = validate_write(merged)
    if err:
        return (
            _minimal_error_row(
                batch_id=batch_id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                reason_code=_invalid_field_reason(err),
            ),
            CLASS_INVALID,
        )
    if parsed is None:
        return (
            _minimal_error_row(
                batch_id=batch_id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                reason_code=REASON_VALIDATION,
            ),
            CLASS_INVALID,
        )
    after = {f: getattr(parsed, f) for f in DATA_FIELDS}
    diffs = field_diff(
        before,
        after,
        fields=None,
        clear_blanks=clear_blanks,
        supplied_keys=supplied,
    )
    if diffs is None:
        return (
            _minimal_error_row(
                batch_id=batch_id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                reason_code=REASON_VALIDATION,
            ),
            CLASS_INVALID,
        )
    apply_payload = changed_payload(diffs)
    apply_payload["voter_id"] = voter_id
    apply_payload["_restore"] = True
    return (
        VoterImportRow(
            batch_id=batch_id,
            row_number=offset,
            classification=CLASS_DELETED_EXISTING,
            voter_id=voter_id,
            payload_json=encode(apply_payload),
            before_json=encode({"voter_id": voter_id, "revision": existing.revision}),
            diff_json=None,
            before_revision=existing.revision,
            invalid_reason=REASON_SOFT_DELETED,
        ),
        CLASS_DELETED_EXISTING,
    )


def _classify_new(
    *,
    batch_id: int,
    offset: int,
    voter_id: str,
    payload_row: dict[str, Any],
) -> tuple[VoterImportRow, str]:
    parsed, err = validate_write(payload_row)
    if err:
        return (
            _minimal_error_row(
                batch_id=batch_id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                reason_code=_invalid_field_reason(err),
            ),
            CLASS_INVALID,
        )
    if parsed is None:
        return (
            _minimal_error_row(
                batch_id=batch_id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                reason_code=REASON_VALIDATION,
            ),
            CLASS_INVALID,
        )
    after = {f: getattr(parsed, f) for f in DATA_FIELDS}
    return (
        VoterImportRow(
            batch_id=batch_id,
            row_number=offset,
            classification=CLASS_NEW,
            voter_id=voter_id,
            payload_json=encode(after),
            before_json=None,
            before_revision=None,
        ),
        CLASS_NEW,
    )


def _classify_full(
    *,
    batch: VoterImportBatch,
    offset: int,
    payload_row: dict[str, Any],
    voter_id: str,
    existing: Voter | None,
    clear_blanks: bool,
    payloads_for_scope: list[dict[str, Any]],
) -> tuple[VoterImportRow, str]:
    payloads_for_scope.append(payload_row)
    if existing is not None and existing.deleted_at is None:
        return _classify_update(
            batch_id=batch.id,
            offset=offset,
            voter_id=voter_id,
            payload_row=payload_row,
            before=snapshot_voter(existing),
            before_revision=existing.revision,
            selected_fields=None,
            clear_blanks=clear_blanks,
        )
    if existing is not None and existing.hard_deleted_at is not None:
        return (
            _minimal_error_row(
                batch_id=batch.id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                reason_code=REASON_HARD_DELETED,
            ),
            CLASS_INVALID,
        )
    if existing is not None and is_unrecoverable_soft_delete(existing):
        return (
            _minimal_error_row(
                batch_id=batch.id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                reason_code=REASON_UNRESTORABLE,
            ),
            CLASS_INVALID,
        )
    if existing is not None and existing.deleted_at is not None:
        return _classify_soft_deleted_restore(
            batch_id=batch.id,
            offset=offset,
            voter_id=voter_id,
            payload_row=payload_row,
            existing=existing,
            clear_blanks=clear_blanks,
        )
    return _classify_new(
        batch_id=batch.id,
        offset=offset,
        voter_id=voter_id,
        payload_row=payload_row,
    )


def _classify_row(
    *,
    batch: VoterImportBatch,
    import_type: str,
    offset: int,
    payload_row: dict[str, Any],
    voter_id: str | None,
    early_error: str | None,
    existing: Voter | None,
    selected_fields: list[str] | None,
    clear_blanks: bool,
    payloads_for_scope: list[dict[str, Any]],
) -> tuple[VoterImportRow, str]:
    if early_error and voter_id and early_error == REASON_DUPLICATE:
        return (
            _minimal_error_row(
                batch_id=batch.id,
                offset=offset,
                classification=CLASS_DUPLICATE,
                voter_id=voter_id,
                reason_code=REASON_DUPLICATE,
            ),
            CLASS_DUPLICATE,
        )
    if early_error:
        return (
            _minimal_error_row(
                batch_id=batch.id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                reason_code=early_error,
            ),
            CLASS_INVALID,
        )
    if voter_id is None:
        return (
            _minimal_error_row(
                batch_id=batch.id,
                offset=offset,
                classification=CLASS_INVALID,
                voter_id=None,
                reason_code=early_error or REASON_VOTER_REQUIRED,
            ),
            CLASS_INVALID,
        )
    if import_type == TYPE_PARTIAL:
        return _classify_partial(
            batch_id=batch.id,
            offset=offset,
            voter_id=voter_id,
            payload_row=payload_row,
            existing=existing,
            selected_fields=selected_fields,
            clear_blanks=clear_blanks,
        )
    return _classify_full(
        batch=batch,
        offset=offset,
        payload_row=payload_row,
        voter_id=voter_id,
        existing=existing,
        clear_blanks=clear_blanks,
        payloads_for_scope=payloads_for_scope,
    )


def _add_missing_rows(
    db: Session,
    batch: VoterImportBatch,
    *,
    scope: dict[str, str],
    seen_in_file: dict[str, int],
    staging_rows: list[VoterImportRow],
    counts: dict[str, int],
    scope_max_voters: int,
) -> None:
    from app.services.voter_imports.constants import IN_CHUNK

    filters = [Voter.deleted_at.is_(None)]
    for field, value in scope.items():
        if field not in SCOPE_FIELDS:
            raise ServiceError(f"Unknown scope field: {field}", 400, "scope")
        filters.append(getattr(Voter, field) == value)
    scope_total = int(db.scalar(select(func.count()).select_from(Voter).where(*filters)) or 0)
    if scope_total > scope_max_voters:
        raise ServiceError(
            f"Confirmed scope covers {scope_total} live voters; the limit is "
            f"{scope_max_voters}. Narrow the scope or raise "
            "NATHAVARAM_IMPORT_SCOPE_MAX_VOTERS.",
            400,
            "scope",
        )
    after_id = ""
    while True:
        page = list(
            db.scalars(
                select(Voter)
                .where(*filters, Voter.voter_id > after_id)
                .order_by(Voter.voter_id.asc())
                .limit(IN_CHUNK)
            ).all()
        )
        if not page:
            break
        for voter in page:
            after_id = voter.voter_id
            # Compare like-with-like: INVALID/DUPLICATE rows store hashed voter_id,
            # while live voters and matched rows use the raw EPIC.
            hashed = hash_voter_id_for_import(voter.voter_id)
            if voter.voter_id in seen_in_file or (
                hashed is not None and hashed in seen_in_file
            ):
                continue
            staging_rows.append(
                VoterImportRow(
                    batch_id=batch.id,
                    row_number=0,
                    classification=CLASS_MISSING,
                    voter_id=voter.voter_id,
                    payload_json=encode({}),
                    before_json=encode({"deleted_at": None}),
                    before_revision=voter.revision,
                    invalid_reason=REASON_MISSING_FROM_SCOPE,
                )
            )
            counts[CLASS_MISSING] += 1
        if len(page) < IN_CHUNK:
            break


def _validate_stage_args(
    import_type: str, selected_fields: list[str] | None
) -> None:
    if import_type not in TYPES:
        raise ServiceError("import_type must be full or partial", 400, "import_type")
    if import_type == TYPE_FULL and selected_fields is not None:
        raise ServiceError("selected_fields is only valid for partial imports", 400, "selected_fields")
    if selected_fields is None:
        return
    if not selected_fields:
        raise ServiceError(
            "Select at least one field when using selected-fields mode",
            400,
            "selected_fields",
        )
    bad = [f for f in selected_fields if f not in DATA_FIELDS or f == "voter_id"]
    if bad:
        raise ServiceError(f"Unknown selected fields: {', '.join(bad)}", 400, "selected_fields")


def _clean_explicit_scope(
    *,
    import_type: str,
    explicit_scope: dict[str, str] | None,
    scope_confirmed: bool,
    may_scope: bool,
) -> tuple[dict[str, str], bool]:
    """Only Manager / Super Admin may set Full-import scope for missing flagging."""
    cleaned: dict[str, str] = {}
    if import_type != TYPE_FULL:
        return cleaned, False
    if not may_scope:
        return cleaned, False
    if not explicit_scope:
        return cleaned, bool(scope_confirmed)
    for field, value in explicit_scope.items():
        if field not in SCOPE_FIELDS:
            raise ServiceError(f"Unknown scope field: {field}", 400, "scope")
        text = str(value or "").strip()
        if not text:
            continue
        max_len = SCOPE_FIELD_MAX_LEN.get(field, 128)
        if len(text) > max_len:
            raise ServiceError(
                f"scope_{field} exceeds {max_len} characters",
                400,
                f"scope_{field}",
            )
        cleaned[field] = text
    return cleaned, bool(scope_confirmed)


def _classify_prepared_rows(
    *,
    batch: VoterImportBatch,
    import_type: str,
    prepared: list,
    by_id: dict[str, Voter],
    selected_fields: list[str] | None,
    clear_blanks: bool,
) -> tuple[list[VoterImportRow], dict[str, int], list[dict[str, Any]]]:
    staging_rows: list[VoterImportRow] = []
    payloads_for_scope: list[dict[str, Any]] = []
    counts = {
        CLASS_NEW: 0,
        CLASS_MATCHED_CHANGED: 0,
        CLASS_MATCHED_UNCHANGED: 0,
        CLASS_DUPLICATE: 0,
        CLASS_INVALID: 0,
        CLASS_MISSING: 0,
        CLASS_DELETED_EXISTING: 0,
    }
    for offset, payload_row, voter_id, early_error in prepared:
        row, klass = _classify_row(
            batch=batch,
            import_type=import_type,
            offset=offset,
            payload_row=payload_row,
            voter_id=voter_id,
            early_error=early_error,
            existing=by_id.get(voter_id) if voter_id else None,
            selected_fields=selected_fields,
            clear_blanks=clear_blanks,
            payloads_for_scope=payloads_for_scope,
        )
        staging_rows.append(row)
        counts[klass] = counts.get(klass, 0) + 1
    return staging_rows, counts, payloads_for_scope


def _attach_scope_and_missing(
    db: Session,
    batch: VoterImportBatch,
    *,
    cfg: Settings,
    cleaned_explicit: dict[str, str],
    scope_confirmed: bool,
    seen_in_file: dict[str, int],
    staging_rows: list[VoterImportRow],
    counts: dict[str, int],
    payloads_for_scope: list[dict[str, Any]],
) -> None:
    from app.services.voter_imports.constants import DEFAULT_SCOPE_MAX_VOTERS

    inferred = infer_scope(payloads_for_scope)
    if cleaned_explicit and scope_confirmed:
        batch.scope_json = encode(cleaned_explicit)
        batch.scope_confirmed = True
        scope_max = int(
            getattr(cfg, "import_scope_max_voters", DEFAULT_SCOPE_MAX_VOTERS)
            or DEFAULT_SCOPE_MAX_VOTERS
        )
        _add_missing_rows(
            db,
            batch,
            scope=cleaned_explicit,
            seen_in_file=seen_in_file,
            staging_rows=staging_rows,
            counts=counts,
            scope_max_voters=max(1, scope_max),
        )
    elif inferred and not batch.scope_json:
        batch.scope_json = encode(inferred)
        batch.scope_confirmed = False


def _set_batch_counts(batch: VoterImportBatch, counts: dict[str, int]) -> None:
    batch.count_new = counts[CLASS_NEW]
    batch.count_matched_changed = counts[CLASS_MATCHED_CHANGED]
    batch.count_matched_unchanged = counts[CLASS_MATCHED_UNCHANGED]
    batch.count_duplicate = counts[CLASS_DUPLICATE]
    batch.count_invalid = counts[CLASS_INVALID]
    batch.count_missing = counts[CLASS_MISSING]
    batch.count_deleted_existing = counts.get(CLASS_DELETED_EXISTING, 0)


def _check_and_record_import_upload_attempt(
    db: Session, user: User, settings: Settings
) -> None:
    """Per-user rolling-minute cap; records this attempt before parse (rejects count too)."""
    from app.models import ImportUploadAttempt

    limit = int(getattr(settings, "import_upload_rate_limit", 30) or 30)
    if limit < 1:
        return
    cutoff = dump_dt(datetime.now(timezone.utc) - timedelta(minutes=1))
    count = int(
        db.scalar(
            select(func.count())
            .select_from(ImportUploadAttempt)
            .where(
                ImportUploadAttempt.user_id == user.id,
                ImportUploadAttempt.created_at >= cutoff,
            )
        )
        or 0
    )
    if count >= limit:
        raise ServiceError(
            f"Import upload rate limit exceeded ({limit} per minute). Try again shortly.",
            429,
            "rate_limit",
        )
    db.add(ImportUploadAttempt(user_id=user.id, created_at=now()))
    db.commit()


def _payload_sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _reject_duplicate_failed_payload(
    db: Session, user: User, digest: str
) -> None:
    """If a prior auto-commit failed for the same bytes, refuse a silent duplicate."""
    prior = db.scalar(
        select(VoterImportBatch)
        .where(
            VoterImportBatch.submitted_by == user.id,
            VoterImportBatch.payload_sha256 == digest,
            VoterImportBatch.status == STATUS_FAILED,
        )
        .order_by(VoterImportBatch.id.desc())
        .limit(1)
    )
    if prior is not None:
        raise ServiceError(
            f"A previous auto-commit for this file failed (batch {prior.id}). "
            "Open that batch or change the file before uploading again.",
            409,
            "duplicate_failed",
        )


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
    _validate_stage_args(import_type, selected_fields)

    cfg = settings or load_settings()
    # Rate-limit before parse; every attempt (including rejected uploads) is counted.
    _check_and_record_import_upload_attempt(db, user, cfg)

    headers, raw_rows, label = read_upload(filename, payload)
    mapped, rows_read = parse_table(headers, raw_rows, label)
    if rows_read == 0:
        raise ImportRejected(f"{label} has no data rows")

    digest = _payload_sha256(payload)
    _reject_duplicate_failed_payload(db, user, digest)
    # clear_blanks always requires approval (even when the type gate is off).
    # Gate-off auto-commit intentionally bypasses self-approval: when the gate is off
    # there is no approval step, so Manager / Super Admin uploads apply immediately
    # (including the submitter's own file). A User always stages. Documented in SCHEMA.md.
    gate_off = not approval_required(import_type, cfg)
    auto_commit = gate_off and can_review_imports(user) and not bool(clear_blanks)
    may_scope = can_review_imports(user)
    cleaned_explicit, scope_confirmed = _clean_explicit_scope(
        import_type=import_type,
        explicit_scope=explicit_scope,
        scope_confirmed=scope_confirmed,
        may_scope=may_scope,
    )

    batch = VoterImportBatch(
        import_type=import_type,
        filename=(filename or "upload")[:255],
        status=STATUS_APPROVED if auto_commit else STATUS_PENDING,
        submitted_by=user.id,
        submitted_at=now(),
        clear_blanks=bool(clear_blanks),
        selected_fields_json=encode(selected_fields) if selected_fields is not None else None,
        scope_confirmed=bool(
            import_type == TYPE_FULL and may_scope and scope_confirmed and cleaned_explicit
        ),
        source_id=source_id,
        total_rows=rows_read,
        payload_sha256=digest,
    )
    if import_type == TYPE_FULL and may_scope and cleaned_explicit and scope_confirmed:
        batch.scope_json = encode(cleaned_explicit)
    db.add(batch)
    db.flush()

    prepared, file_ids, seen_in_file = _prepare_ids(mapped)
    by_id = load_voters_by_ids(db, file_ids)
    staging_rows, counts, payloads_for_scope = _classify_prepared_rows(
        batch=batch,
        import_type=import_type,
        prepared=prepared,
        by_id=by_id,
        selected_fields=selected_fields,
        clear_blanks=clear_blanks,
    )
    if import_type == TYPE_FULL:
        _attach_scope_and_missing(
            db,
            batch,
            cfg=cfg,
            cleaned_explicit=cleaned_explicit,
            scope_confirmed=scope_confirmed,
            seen_in_file=seen_in_file,
            staging_rows=staging_rows,
            counts=counts,
            payloads_for_scope=payloads_for_scope,
        )
    _set_batch_counts(batch, counts)
    db.add_all(staging_rows)
    db.flush()
    # Persist staging first so a failed auto-commit apply can recover to pending
    # (apply must not share an uncommitted txn with the initial insert).
    db.commit()
    db.refresh(batch)
    if auto_commit:
        _run_auto_commit(db, batch, user)
        db.commit()
        db.refresh(batch)
    audit("stage", user, batch, rows=rows_read)
    return batch


def _recover_failed_auto_commit(db: Session, batch_id: int, exc: Exception) -> None:
    """Mark a failed auto-commit as ``failed`` so a retry cannot create a duplicate batch.

    ``payload_sha256`` on the failed row blocks re-upload of the same bytes (see
    ``_reject_duplicate_failed_payload``). Clear apply side-effects so the batch is inert.
    ``review_note`` stores only a stable code + exception class — never ``str(exc)`` (PII).
    """
    import logging

    from app.services.retention import scrub_import_batch_pii_immediate
    from app.services.voter_imports.commit import transition_batch
    from app.services.voter_imports.constants import AUTO_COMMIT_FAILED

    exc_name = type(exc).__name__
    logging.getLogger("nathavaram.voter_imports").error(
        "import auto-commit failed reason=%s exc_type=%s",
        AUTO_COMMIT_FAILED,
        exc_name,
    )
    from_status = STATUS_COMMITTED
    batch_now = db.get(VoterImportBatch, batch_id)
    if batch_now is not None and batch_now.status == STATUS_APPROVED:
        from_status = STATUS_APPROVED
    transition_batch(
        db,
        batch_id,
        from_status=from_status,
        values={
            "status": STATUS_FAILED,
            "review_note": f"{AUTO_COMMIT_FAILED}:{exc_name}",
            "reviewed_by": None,
            "reviewed_at": None,
            "committed_at": None,
            "committed_by": None,
            "filename": "failed-upload",
        },
        conflict_message="Auto-commit recovery race",
    )
    for row in db.scalars(
        select(VoterImportRow).where(VoterImportRow.batch_id == batch_id)
    ).all():
        row.row_decision = None
        row.applied_revision = None
        row.invalid_reason = (
            None
            if row.classification
            not in {CLASS_INVALID, CLASS_DUPLICATE, CLASS_DELETED_EXISTING}
            else row.invalid_reason
        )
    batch_now = db.get(VoterImportBatch, batch_id)
    if batch_now is not None:
        scrub_import_batch_pii_immediate(db, batch_now, keep_review_note=True)
    db.commit()


def _run_auto_commit(db: Session, batch: VoterImportBatch, user: User) -> None:
    from app.services.revision import advance_pull_high_water
    from app.services.voter_imports.apply import (
        _planned_missing_inactive,
        count_commit_revisions,
        release_missing_daily_cap_reservation,
        reserve_missing_daily_cap,
    )
    from app.services.voter_imports.commit import (
        apply_commit_rows,
        auto_approve_rows,
        transition_batch,
    )
    from app.services.voter_imports.util import allocate_revisions_for_apply

    created_now = False
    try:
        auto_approve_rows(db, batch)
        db.flush()
        rows_for_rev = list(
            db.scalars(select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)).all()
        )
        # Cap reserve before transition (SQLite early-commits; reverse only if created now).
        planned = _planned_missing_inactive(rows_for_rev, batch)
        ledger, created_now = reserve_missing_daily_cap(db, batch, user, planned)
        stamp = now()
        # CAS APPROVED → COMMITTED before apply; allocate in the same txn as writes.
        # Gate-off path: self-approval is intentionally bypassed (no approval step).
        transition_batch(
            db,
            batch.id,
            from_status=STATUS_APPROVED,
            values={
                "status": STATUS_COMMITTED,
                "committed_at": stamp,
                "committed_by": user.id,
                "reviewed_by": user.id,
                "reviewed_at": stamp,
            },
            conflict_message="Auto-commit race",
        )
        db.refresh(batch)
        rev_pool = allocate_revisions_for_apply(
            db, count_commit_revisions(rows_for_rev, batch)
        )
        apply_commit_rows(
            db,
            batch,
            actor=user,
            revisions=rev_pool,
            ledger=ledger,
            skip_cap_reserve=True,
        )
        advance_pull_high_water(db)
        audit("auto_commit", user, batch)
    except Exception as exc:
        db.rollback()
        if created_now:
            try:
                release_missing_daily_cap_reservation(db, batch.id)
            except Exception:
                db.rollback()
        try:
            _recover_failed_auto_commit(db, batch.id, exc)
        except Exception:
            db.rollback()
        raise ServiceError(
            f"Import auto-commit failed ({type(exc).__name__}). "
            "The batch was marked failed; change the file or contact an admin before retrying.",
            500,
            "auto_commit",
        ) from None
