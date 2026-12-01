"""Parse uploads and classify row diffs for staged imports."""

from __future__ import annotations

from typing import Any, Iterable

from pydantic import ValidationError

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
from app.schemas import VoterWrite
from app.services.impex import ImportRejected, _clean_message, _decode, _read_xlsx, detect_upload_kind
from app.services.voter_imports.constants import SCOPE_FIELDS
from app.validation import csv_unsafe


def map_headers(headers: list[str], label: str) -> list[str]:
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


def raw_to_payload(raw: dict[str, str]) -> dict[str, Any]:
    return {
        NORMALIZED_HEADER_FIELDS[normalize_header(key)]: csv_unsafe(value)
        for key, value in raw.items()
        if normalize_header(key) in NORMALIZED_HEADER_FIELDS
    }


def parse_table(
    headers: list[str],
    rows: Iterable[tuple[int, dict[str, str]]],
    label: str,
) -> tuple[list[tuple[int, dict[str, Any]]], int]:
    map_headers(headers, label)
    out: list[tuple[int, dict[str, Any]]] = []
    rows_read = 0
    for offset, raw in rows:
        rows_read += 1
        if rows_read > IMPORT_ROW_LIMIT:
            raise ImportRejected(f"{label} exceeds {IMPORT_ROW_LIMIT} data rows")
        out.append((offset, raw_to_payload(raw)))
    return out, rows_read


def read_upload(
    filename: str, payload: bytes
) -> tuple[list[str], list[tuple[int, dict[str, str]]], str]:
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


def infer_scope(payloads: list[dict[str, Any]]) -> dict[str, str]:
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


def apply_merge_values(
    existing: dict[str, Any],
    incoming: dict[str, Any],
    *,
    selected: list[str] | None,
    clear_blanks: bool,
    supplied_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Merge incoming into existing. Blanks/absent never overwrite unless clear_blanks.

    ``supplied_keys``: columns present in the file row (even if blank). Absent columns
    are never written unless clear_blanks is on *and* the column was selected/supplied.
    """
    out = dict(existing)
    keys = selected if selected is not None else [f for f in DATA_FIELDS if f != "voter_id"]
    present = supplied_keys if supplied_keys is not None else set(incoming)
    for field in keys:
        if field == "voter_id":
            continue
        if field not in present:
            continue
        if field not in incoming:
            continue
        value = incoming[field]
        blank = value is None or value == ""
        if blank and not clear_blanks:
            continue
        out[field] = value
    return out


def field_diff(
    before: dict[str, Any] | None,
    after: dict[str, Any],
    *,
    fields: list[str] | None,
    clear_blanks: bool,
    supplied_keys: set[str] | None = None,
) -> dict[str, dict[str, Any]] | None:
    """field → {existing, imported} for values that would change after VoterWrite normalize.

    Returns ``None`` when ``after`` cannot be normalized — callers must classify invalid
    rather than comparing raw values (avoids spurious matched_changed).
    """
    watch = fields if fields is not None else [f for f in DATA_FIELDS if f != "voter_id"]
    before_norm = normalize_compare_snapshot(before or {})
    if before_norm is None:
        before_norm = {}
    after_norm = normalize_compare_snapshot(after)
    if after_norm is None:
        return None
    present = supplied_keys
    diffs: dict[str, dict[str, Any]] = {}
    for field in watch:
        if field == "voter_id":
            continue
        if present is not None and field not in present and not clear_blanks:
            continue
        if fields is not None and field not in (present or after):
            continue
        imported = after_norm.get(field)
        blank = imported is None or imported == ""
        if blank and not clear_blanks and before_norm:
            continue
        # Absent column (not in file): never treat as a change unless clear_blanks.
        if present is not None and field not in present:
            continue
        existing = before_norm.get(field)
        if existing != imported:
            if field == "is_local" and existing is not None and imported is not None:
                if bool(existing) == bool(imported):
                    continue
            diffs[field] = {"existing": existing, "imported": imported}
    return diffs


def changed_payload(diffs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {field: meta["imported"] for field, meta in diffs.items()}


def validate_write(payload: dict[str, Any]) -> tuple[VoterWrite | None, str | None]:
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


def normalize_compare_snapshot(data: dict[str, Any]) -> dict[str, Any] | None:
    """Run values through VoterWrite rules so staging comparisons match stored forms.

    Returns ``None`` when validation fails — never fall back to raw values (that caused
    spurious matched_changed rows).
    """
    # Ensure required keys for validation; use placeholders then drop if not in input.
    probe = {**data}
    if "voter_id" not in probe or not probe.get("voter_id"):
        probe["voter_id"] = "ZZZ0000000"
    if "first_name" not in probe or not probe.get("first_name"):
        probe["first_name"] = "Placeholder"
    parsed, err = validate_write(probe)
    if err or parsed is None:
        return None
    out = {f: getattr(parsed, f) for f in DATA_FIELDS}
    # Keep only keys that were present (or voter_id/first_name placeholders).
    return {k: out[k] for k in data if k in out}
