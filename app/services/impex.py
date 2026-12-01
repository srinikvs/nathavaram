"""CSV/Excel read helpers for staged imports, plus CSV and Excel export.

Direct voter writes (legacy ``import_csv`` / ``import_upload``) were removed — every
import path must go through ``stage_import``.
"""

from __future__ import annotations

import csv
import io
import zipfile
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path, PurePath

from openpyxl import Workbook, load_workbook

from app.constants import CSV_HEADERS, IMPORT_ROW_LIMIT, VOTER_COLUMNS
from app.models import Voter
from app.validation import csv_safe, local_label


XLSX_LABEL = "Excel file"
ACCEPTED_SUFFIXES = frozenset({".csv", ".xlsx"})
ZIP_MAGIC = b"PK"
OLE_MAGIC = b"\xd0\xcf\x11\xe0"
XLSX_UNPACKED_LIMIT = 100 * 1024 * 1024
XLSX_ENTRY_LIMIT = 512
XLSX_DECOMPRESS_CHUNK = 64 * 1024
LEGACY_OR_LOCKED_MESSAGE = (
    "This looks like a legacy .xls or password-protected Excel file. Only .csv and .xlsx "
    "are accepted; remove the password and save as .xlsx"
)


class ImportRejected(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _clean_message(message: str) -> str:
    prefix = "Value error, "
    if message.startswith(prefix):
        return message[len(prefix) :]
    return message


def _decode(payload: bytes) -> str:
    if payload.startswith(b"\xff\xfe") or payload.startswith(b"\xfe\xff"):
        raise ImportRejected("CSV must be UTF-8. UTF-16 files are not accepted.")
    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ImportRejected("CSV must be UTF-8 so Telugu text is preserved.") from exc


def detect_upload_kind(filename: str, payload: bytes) -> str:
    """Return "csv" or "xlsx", or raise ImportRejected for any other file type."""
    suffix = PurePath(filename or "").suffix.lower()
    if suffix not in ACCEPTED_SUFFIXES:
        hint = " (legacy .xls is not supported; save as .xlsx)" if suffix == ".xls" else ""
        raise ImportRejected("Only .csv and .xlsx files are accepted" + hint)
    if payload.startswith(OLE_MAGIC):
        raise ImportRejected(LEGACY_OR_LOCKED_MESSAGE)
    if suffix == ".xlsx" or payload.startswith(ZIP_MAGIC):
        return "xlsx"
    return "csv"


def oversize_message(filename: str) -> str:
    if PurePath(filename or "").suffix.lower() == ".csv":
        return "CSV larger than 5 MB"
    return "CSV and Excel uploads larger than 5 MB are not accepted"


def _cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (float, Decimal)):
        if value != value or value in (float("inf"), float("-inf")):
            return ""
        return str(int(value)) if value == int(value) else str(value)
    if isinstance(value, datetime):
        return value.isoformat(sep=" ") if value.time() != time() else value.date().isoformat()
    if isinstance(value, (date, time)):
        return value.isoformat()
    return str(value)


def _materialize_xlsx_under_cap(payload: bytes) -> io.BytesIO:
    """Decompress once under the 100 MB unpacked cap; return a rewritten zip for openpyxl.

    Do not trust ZIP header ``file_size`` (zip bombs). Stream each entry; refuse past the
    unpacked budget. openpyxl then reads the already-bounded rewrite (no second bomb check).
    """
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        infos = [info for info in archive.infolist() if not info.is_dir()]
        if len(infos) > XLSX_ENTRY_LIMIT:
            raise ImportRejected(
                f"{XLSX_LABEL} has too many entries (max {XLSX_ENTRY_LIMIT})"
            )
        total = 0
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as rewritten:
            for info in infos:
                buf = io.BytesIO()
                with archive.open(info, "r") as handle:
                    while True:
                        chunk = handle.read(XLSX_DECOMPRESS_CHUNK)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > XLSX_UNPACKED_LIMIT:
                            raise ImportRejected(
                                f"{XLSX_LABEL} is too large when unpacked"
                            )
                        buf.write(chunk)
                # Preserve path; store uncompressed entry bytes (already counted).
                rewritten.writestr(info.filename, buf.getvalue())
    out.seek(0)
    return out


def _read_xlsx(payload: bytes) -> tuple[list[str], list[tuple[int, dict[str, str]]]]:
    """First sheet as (headers, [(sheet row number, {header: text})]); blank rows are dropped."""
    if payload.startswith(OLE_MAGIC):
        raise ImportRejected(LEGACY_OR_LOCKED_MESSAGE)
    if not payload.strip():
        raise ImportRejected(f"{XLSX_LABEL} is empty")
    corrupt = ImportRejected(
        f"{XLSX_LABEL} could not be read. It may be corrupt or password-protected; "
        "re-save it as .xlsx without a password"
    )
    if not payload.startswith(ZIP_MAGIC):
        raise corrupt
    try:
        safe = _materialize_xlsx_under_cap(payload)
        book = load_workbook(safe, read_only=True, data_only=True)
    except ImportRejected:
        raise
    except Exception as exc:  # openpyxl and zipfile raise many types for bad files
        raise corrupt from exc
    table: list[tuple[int, list[str]]] = []
    try:
        if not book.worksheets:
            raise ImportRejected(f"{XLSX_LABEL} has no sheets")
        for number, raw in enumerate(book.worksheets[0].iter_rows(values_only=True), start=1):
            if number > IMPORT_ROW_LIMIT * 2:
                raise ImportRejected(f"{XLSX_LABEL} exceeds {IMPORT_ROW_LIMIT} data rows")
            cells = [_cell_text(value) for value in raw]
            if any(text.strip() for text in cells):
                table.append((number, cells))
    except ImportRejected:
        raise
    except Exception as exc:
        raise corrupt from exc
    finally:
        book.close()
    if not table:
        raise ImportRejected(f"{XLSX_LABEL} is empty")
    headers = [text.strip() for text in table[0][1]]
    while headers and not headers[-1]:
        headers.pop()
    width = len(headers)
    rows = [
        (number, dict(zip(headers, (cells + [""] * width)[:width]))) for number, cells in table[1:]
    ]
    return headers, rows


def voters_to_csv(voters: list[Voter]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(list(CSV_HEADERS))
    for voter in voters:
        writer.writerow([_cell(voter, name) for name, _label in VOTER_COLUMNS])
    return buffer.getvalue()


def voters_to_xlsx(voters: list[Voter]) -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.title = "Voters"
    sheet.append(list(CSV_HEADERS))
    for voter in voters:
        sheet.append([_cell(voter, name) for name, _label in VOTER_COLUMNS])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def sample_xlsx_bytes(csv_path: Path) -> bytes:
    """Build the fake sample workbook from sample/voters_sample.csv (no .xlsx is stored)."""
    book = Workbook()
    sheet = book.active
    sheet.title = "Voters"
    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.reader(handle):
            sheet.append(row)
    sheet.freeze_panes = "A2"
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _cell(voter: Voter, name: str) -> str:
    value = getattr(voter, name)
    if name == "is_local":
        return local_label(value)
    return csv_safe(value)
