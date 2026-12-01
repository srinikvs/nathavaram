"""Stage Full/Partial uploads into import batch + rows."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, load_settings
from app.constants import DATA_FIELDS
from app.errors import ServiceError
from app.models import User, Voter, VoterImportBatch, VoterImportRow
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
    SCOPE_FIELD_MAX_LEN,
    SCOPE_FIELDS,
    STATUS_APPROVED,
    STATUS_COMMITTED,
    STATUS_PENDING,
    TYPE_FULL,
    TYPE_PARTIAL,
    TYPES,
)
from app.services.voter_imports.parse import (
    apply_merge_values,
    changed_payload,
    field_diff,
    infer_scope,
    parse_table,
    read_upload,
    validate_write,
)
from app.permissions import can_review_imports
from app.services.voter_imports.queries import approval_required, ensure_can_upload
from app.services.voter_imports.util import (
    audit,
    encode,
    load_voters_by_ids,
    now,
    snapshot_voter,
)


def _truncate_voter_id(voter_id: str | None) -> str | None:
    """Short opaque id for INVALID/DUPLICATE staging (no full EPIC in payload)."""
    if not voter_id:
        return None
    text = str(voter_id)
    if len(text) <= 8:
        return text
    return f"{text[:3]}…{text[-3:]}"


def _minimal_error_row(
    *,
    batch_id: int,
    offset: int,
    classification: str,
    voter_id: str | None,
    invalid_reason: str,
) -> VoterImportRow:
    """INVALID/DUPLICATE: error + row number + truncated id only (no full snapshots)."""
    return VoterImportRow(
        batch_id=batch_id,
        row_number=offset,
        classification=classification,
        voter_id=_truncate_voter_id(voter_id),
        invalid_reason=invalid_reason,
        payload_json=encode({}),
        before_json=None,
        diff_json=None,
    )


def _prepare_ids(
    mapped: list[tuple[int, dict[str, Any]]],
) -> tuple[list[tuple[int, dict[str, Any], str | None, str | None]], list[str], dict[str, int]]:
    prepared: list[tuple[int, dict[str, Any], str | None, str | None]] = []
    file_ids: list[str] = []
    seen_in_file: dict[str, int] = {}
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
            VoterImportRow(
                batch_id=batch_id,
                row_number=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                invalid_reason=err,
                payload_json=encode(payload_row),
                before_json=encode(before),
                before_revision=before_revision,
            ),
            CLASS_INVALID,
        )
    if parsed is None:
        return (
            VoterImportRow(
                batch_id=batch_id,
                row_number=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                invalid_reason="Validation failed",
                payload_json=encode(payload_row),
                before_json=encode(before),
                before_revision=before_revision,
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
    if early_error and voter_id and "Duplicate VoterId" in early_error:
        return (
            _minimal_error_row(
                batch_id=batch.id,
                offset=offset,
                classification=CLASS_DUPLICATE,
                voter_id=voter_id,
                invalid_reason=early_error,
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
                invalid_reason=early_error,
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
                invalid_reason=early_error or "VoterId is required",
            ),
            CLASS_INVALID,
        )

    if import_type == TYPE_PARTIAL:
        # Match get_active(): soft-/hard-deleted look like not found to non-reviewers.
        if existing is None or existing.deleted_at is not None:
            if existing is None:
                manager_reason = f"VoterId {voter_id} not found for partial update"
            elif existing.hard_deleted_at is not None or is_unrecoverable_soft_delete(existing):
                manager_reason = (
                    f"VoterId {voter_id} belongs to a permanently deleted record "
                    "and cannot be updated"
                )
            else:
                manager_reason = (
                    f"VoterId {voter_id} is soft-deleted; use a Full import with "
                    "restore-deleted opt-in to revive it"
                )
            return (
                _minimal_error_row(
                    batch_id=batch.id,
                    offset=offset,
                    classification=CLASS_INVALID,
                    voter_id=voter_id,
                    invalid_reason=manager_reason,
                ),
                CLASS_INVALID,
            )
        return _classify_update(
            batch_id=batch.id,
            offset=offset,
            voter_id=voter_id,
            payload_row=payload_row,
            before=snapshot_voter(existing),
            before_revision=existing.revision,
            selected_fields=selected_fields,
            clear_blanks=clear_blanks,
        )

    # FULL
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
                invalid_reason=(
                    f"VoterId {voter_id} was permanently deleted (hard-delete / retention) "
                    "and cannot be re-imported until the tombstone is removed"
                ),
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
                invalid_reason=(
                    f"VoterId {voter_id} belongs to a deleted record whose details were "
                    "removed and cannot be restored; permanently delete it first"
                ),
            ),
            CLASS_INVALID,
        )

    if existing is not None and existing.deleted_at is not None:
        # Soft-deleted: never store existing field values. Minimal before_json for CAS;
        # commit reads the live record and fills rollback snapshot then.
        supplied = set(payload_row.keys()) - {"voter_id"}
        # Validate incoming payload alone (no merge with deleted PII).
        parsed, err = validate_write(payload_row)
        if err:
            return (
                _minimal_error_row(
                    batch_id=batch.id,
                    offset=offset,
                    classification=CLASS_INVALID,
                    voter_id=voter_id,
                    invalid_reason=err,
                ),
                CLASS_INVALID,
            )
        if parsed is None:
            return (
                _minimal_error_row(
                    batch_id=batch.id,
                    offset=offset,
                    classification=CLASS_INVALID,
                    voter_id=voter_id,
                    invalid_reason="Validation failed",
                ),
                CLASS_INVALID,
            )
        after = {f: getattr(parsed, f) for f in DATA_FIELDS}
        apply_payload = {k: v for k, v in after.items() if k in supplied or k == "voter_id"}
        apply_payload["_restore"] = True
        return (
            VoterImportRow(
                batch_id=batch.id,
                row_number=offset,
                classification=CLASS_DELETED_EXISTING,
                voter_id=voter_id,
                payload_json=encode(apply_payload),
                before_json=encode({"voter_id": voter_id, "revision": existing.revision}),
                diff_json=None,
                before_revision=existing.revision,
                invalid_reason="Soft-deleted voter; restore requires approver opt-in",
            ),
            CLASS_DELETED_EXISTING,
        )

    parsed, err = validate_write(payload_row)
    if err:
        return (
            VoterImportRow(
                batch_id=batch.id,
                row_number=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                invalid_reason=err,
                payload_json=encode(payload_row),
            ),
            CLASS_INVALID,
        )
    if parsed is None:
        return (
            VoterImportRow(
                batch_id=batch.id,
                row_number=offset,
                classification=CLASS_INVALID,
                voter_id=voter_id,
                invalid_reason="Validation failed",
                payload_json=encode(payload_row),
            ),
            CLASS_INVALID,
        )
    after = {f: getattr(parsed, f) for f in DATA_FIELDS}
    return (
        VoterImportRow(
            batch_id=batch.id,
            row_number=offset,
            classification=CLASS_NEW,
            voter_id=voter_id,
            payload_json=encode(after),
            before_json=None,
            before_revision=None,
        ),
        CLASS_NEW,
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
    from sqlalchemy import func

    from app.services.voter_imports.constants import IN_CHUNK

    filters = [Voter.deleted_at.is_(None)]
    for field, value in scope.items():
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
            if voter.voter_id in seen_in_file:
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
                    invalid_reason="Present in confirmed scope but missing from import file",
                )
            )
            counts[CLASS_MISSING] += 1
        if len(page) < IN_CHUNK:
            break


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

    headers, raw_rows, label = read_upload(filename, payload)
    mapped, rows_read = parse_table(headers, raw_rows, label)
    if rows_read == 0:
        raise ImportRejected(f"{label} has no data rows")

    cfg = settings or load_settings()
    # clear_blanks always requires approval (even when the type gate is off).
    # Approval-off auto-commit is Manager / Super Admin only. A User always stages.
    gate_off = not approval_required(import_type, cfg)
    auto_commit = gate_off and can_review_imports(user) and not bool(clear_blanks)

    cleaned_explicit: dict[str, str] = {}
    # Partial imports never persist scope_json (missing expansion is Full-only).
    if import_type == TYPE_FULL and explicit_scope:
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
            cleaned_explicit[field] = text

    batch = VoterImportBatch(
        import_type=import_type,
        filename=(filename or "upload")[:255],
        status=STATUS_APPROVED if auto_commit else STATUS_PENDING,
        submitted_by=user.id,
        submitted_at=now(),
        clear_blanks=bool(clear_blanks),
        selected_fields_json=encode(selected_fields) if selected_fields is not None else None,
        scope_confirmed=bool(
            import_type == TYPE_FULL and scope_confirmed and cleaned_explicit
        ),
        source_id=source_id,
        total_rows=rows_read,
    )
    if import_type == TYPE_FULL and cleaned_explicit and scope_confirmed:
        batch.scope_json = encode(cleaned_explicit)
    db.add(batch)
    db.flush()

    prepared, file_ids, seen_in_file = _prepare_ids(mapped)
    by_id = load_voters_by_ids(db, file_ids)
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

    if import_type == TYPE_FULL:
        inferred = infer_scope(payloads_for_scope)
        if cleaned_explicit and scope_confirmed:
            batch.scope_json = encode(cleaned_explicit)
            batch.scope_confirmed = True
            scope_max = int(getattr(cfg, "import_scope_max_voters", 20_000) or 20_000)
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

    batch.count_new = counts[CLASS_NEW]
    batch.count_matched_changed = counts[CLASS_MATCHED_CHANGED]
    batch.count_matched_unchanged = counts[CLASS_MATCHED_UNCHANGED]
    batch.count_duplicate = counts[CLASS_DUPLICATE]
    batch.count_invalid = counts[CLASS_INVALID]
    batch.count_missing = counts[CLASS_MISSING]
    batch.count_deleted_existing = counts.get(CLASS_DELETED_EXISTING, 0)

    db.add_all(staging_rows)
    db.flush()

    if auto_commit:
        from app.services.voter_imports.commit import (
            _auto_approve_rows,
            _count_commit_revisions,
            apply_commit_rows,
            transition_batch,
        )
        from app.services.voter_imports.util import allocate_revisions_short

        _auto_approve_rows(db, batch)
        db.flush()
        # Reserve revisions in a short txn so sync_state is not locked across apply.
        rows_for_rev = list(
            db.scalars(select(VoterImportRow).where(VoterImportRow.batch_id == batch.id)).all()
        )
        rev_pool = allocate_revisions_short(db, _count_commit_revisions(rows_for_rev, batch))
        # allocate_revisions_short commits; re-attach batch for the apply transaction.
        db.refresh(batch)
        try:
            apply_commit_rows(db, batch, actor=user, revisions=rev_pool)
            batch.status = STATUS_COMMITTED
            batch.committed_at = now()
            batch.committed_by = user.id
            batch.reviewed_by = user.id
            batch.reviewed_at = batch.committed_at
            audit("auto_commit", user, batch)
        except Exception as exc:
            db.rollback()
            # Do not leave an orphan approved batch after a failed apply.
            try:
                transition_batch(
                    db,
                    batch.id,
                    from_status=STATUS_APPROVED,
                    values={
                        "status": STATUS_PENDING,
                        "review_note": f"Auto-commit failed: {type(exc).__name__}",
                        "reviewed_by": None,
                        "reviewed_at": None,
                    },
                    conflict_message="Auto-commit recovery race",
                )
                db.commit()
            except Exception:
                db.rollback()
            raise

    db.commit()
    db.refresh(batch)
    audit("stage", user, batch, rows=rows_read)
    return batch
