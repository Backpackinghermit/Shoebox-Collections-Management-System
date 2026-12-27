"""Spreadsheet import service: CSV/TSV/XLSX parsing, mapping, validation, dry-run, atomic commit, and undo."""

from __future__ import annotations

import csv
import difflib
import io
import json
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from charset_normalizer import from_bytes
from openpyxl import load_workbook
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.config import AppConfig
from app.models import (
    CollectionObject,
    ConditionReport,
    CustodyReceipt,
    CustomFieldDefinition,
    CustomFieldValue,
    ImportJob,
    ImportJobRow,
    ImportMapping,
    ListItem,
    Location,
    LocationHistory,
    ObjectDocument,
    ObjectImage,
    TreatmentRecord,
    User,
    utcnow,
)
from app.services.audit_service import log_audit_event
from app.services.client_service import get_or_create_client_by_name
from app.services.export_service import sanitize_csv_cell
from app.services.media_service import preview_rel_for_image, resolve_detected_image_format
from app.services.object_service import (
    get_custom_field_choices,
    list_custom_field_definitions,
    parse_date_years,
)

CORE_IMPORT_FIELDS: list[tuple[str, str, int | None]] = [
    ("core:accession_number", "Object / Job # (Required)", 100),
    ("core:accession_date", "Intake date", 30),
    ("core:client_name", "Client", 200),
    ("core:client_reference", "Client Ref #", 100),
    ("core:title", "Title (Required)", 255),
    ("core:object_type", "Object type", 120),
    ("core:maker", "Maker / culture", 255),
    ("core:date_display", "Date", 120),
    ("core:medium", "Materials / medium", 500),
    ("core:dimensions", "Dimensions", 255),
    ("core:condition", "Condition", 120),
    ("core:condition_notes", "Condition notes", None),
    ("core:description", "Description", None),
    ("core:provenance", "Provenance", None),
    ("core:credit_line", "Credit line", 255),
    ("core:keywords", "Keywords", 500),
    ("core:notes", "Notes", None),
    ("core:status", "Status", 60),
    ("core:current_location", "Current location", 500),
]

CORE_FIELD_ALIASES: dict[str, list[str]] = {
    "core:accession_number": ["accession", "accession number", "accession #", "acc no", "acc #", "object number", "object id", "job number", "job #", "catalog number", "id"],
    "core:accession_date": ["accession date", "intake date", "date received", "date accessioned", "acquisition date", "date acquired"],
    "core:client_name": ["client", "client name", "owner", "institution", "sender"],
    "core:client_reference": ["client ref", "client reference", "client id", "owner id", "client accession"],
    "core:title": ["title", "name", "item title", "object title"],
    "core:object_type": ["object type", "object name", "category", "classification", "type"],
    "core:maker": ["maker", "creator", "artist", "author", "culture", "maker / culture", "manufacturer"],
    "core:date_display": ["date", "date range", "year", "circa", "period", "creation date"],
    "core:medium": ["medium", "materials", "material", "medium / materials", "technique"],
    "core:dimensions": ["dimensions", "size", "measurements"],
    "core:condition": ["condition", "condition rating"],
    "core:condition_notes": ["condition notes", "conservation notes", "damage"],
    "core:description": ["description", "summary", "brief description"],
    "core:provenance": ["provenance", "history", "ownership"],
    "core:credit_line": ["credit line", "credit", "donor", "source", "gift of"],
    "core:keywords": ["keywords", "tags", "subjects"],
    "core:notes": ["notes", "remarks", "comments", "general notes"],
    "core:status": ["status", "current status"],
    "core:current_location": ["location", "current location", "storage location", "room", "shelf", "gallery"],
    "special:image_filenames": ["image", "images", "image filename", "image file", "photo", "filename", "picture"],
}

_NORM_RE = re.compile(r"[^a-z0-9]+")


@dataclass
class ValidationIssue:
    """Single row/column validation error or warning."""

    row_number: int
    accession_number: str
    column: str
    severity: str  # 'error' | 'warning'
    message: str


@dataclass
class DryRunPlan:
    """Complete validation and dry-run summary for an import session."""

    total_rows: int
    to_create: int
    to_update: int
    to_skip: int
    error_count: int
    warning_count: int
    issues: list[ValidationIssue]
    prepared_rows: list[dict[str, Any]]
    new_locations: list[str]


def _staging_dir(config: AppConfig) -> Path:
    d = config.data_dir / "imports_staging"
    d.mkdir(parents=True, exist_ok=True)
    return d


def create_import_session(
    config: AppConfig,
    *,
    filename: str,
    raw_bytes: bytes,
) -> dict[str, Any]:
    """Validate uploaded file extension, store raw bytes in staging, and parse initial preview."""
    if not raw_bytes:
        raise ValueError("Uploaded file is empty.")

    ext = Path(filename or "").suffix.lower()
    if ext == ".xls":
        raise ValueError(
            "Legacy .xls files are not supported directly. "
            "Please open the spreadsheet in Excel or LibreOffice and save it as .xlsx or .csv."
        )
    if ext not in {".csv", ".tsv", ".xlsx"}:
        raise ValueError("Unsupported file format. Please upload a .csv, .tsv, or .xlsx file.")

    purge_stale_import_sessions(config)
    token = uuid.uuid4().hex[:16]
    stage = _staging_dir(config)
    raw_path = stage / f"{token}{ext}"
    raw_path.write_bytes(raw_bytes)

    parsed = parse_staged_spreadsheet(
        raw_path,
        encoding_override=None,
        delimiter_override="\t" if ext == ".tsv" else None,
        header_row=None,
    )

    meta = {
        "token": token,
        "filename": Path(filename).name,
        "ext": ext,
        "raw_file": raw_path.name,
        "encoding": parsed["encoding"],
        "delimiter": parsed["delimiter"],
        "header_row": parsed["header_row"],
        "mapping": {},
        "multi_value_delimiter": ";",
        "date_format": "mdy",
        "image_folder": "",
        "auto_create_locations": True,
        "auto_add_choices": True,
        "mode": "skip",
        "skip_error_rows": False,
    }
    save_import_session_meta(config, token, meta)
    return {**meta, **parsed}


def load_import_session_meta(config: AppConfig, token: str) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f]{16}", token or ""):
        raise LookupError("Import session not found.")
    meta_path = _staging_dir(config) / f"{token}.json"
    if not meta_path.is_file():
        raise LookupError("Import session expired or was not found.")
    return json.loads(meta_path.read_text(encoding="utf-8"))


def save_import_session_meta(config: AppConfig, token: str, meta: dict[str, Any]) -> None:
    meta_path = _staging_dir(config) / f"{token}.json"
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def _detect_csv_encoding(raw_bytes: bytes) -> str:
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    try:
        raw_bytes.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        best = from_bytes(raw_bytes).best()
        if best and best.encoding:
            return best.encoding
        return "cp1252"


def _detect_csv_delimiter(sample_text: str) -> str:
    lines = [ln for ln in sample_text.splitlines()[:15] if ln.strip()]
    sample = "\n".join(lines)
    if not sample:
        return ","
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        return dialect.delimiter
    except csv.Error:
        counts = {d: sample.count(d) for d in (",", ";", "\t")}
        best_delim = max(counts, key=lambda k: counts[k])
        return best_delim if counts[best_delim] > 0 else ","


def _format_xlsx_cell(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val).strip()


def parse_staged_spreadsheet(
    raw_path: Path,
    *,
    encoding_override: str | None = None,
    delimiter_override: str | None = None,
    header_row: int | None = None,
) -> dict[str, Any]:
    """Parse all rows from a staged CSV/TSV or XLSX file and return headers + rows + preview."""
    ext = raw_path.suffix.lower()
    raw_bytes = raw_path.read_bytes()

    all_rows: list[list[str]] = []
    encoding = "xlsx"
    delimiter = ","

    if ext == ".xlsx":
        wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
        ws = wb.active
        if ws is not None:
            for row in ws.iter_rows(values_only=True):
                formatted = [_format_xlsx_cell(c) for c in row]
                all_rows.append(formatted)
        wb.close()
    else:
        encoding = encoding_override or _detect_csv_encoding(raw_bytes)
        try:
            decoded = raw_bytes.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            encoding = "latin-1"
            decoded = raw_bytes.decode("latin-1", errors="replace")

        delimiter = delimiter_override or ("\t" if ext == ".tsv" else _detect_csv_delimiter(decoded[:8192]))
        if delimiter == "\\t":
            delimiter = "\t"
        reader = csv.reader(io.StringIO(decoded), delimiter=delimiter)
        for row in reader:
            all_rows.append([c.strip() for c in row])

    # Auto-detect header row (1-based) as first row with >= 2 non-empty cells (or first non-empty row)
    detected_header_idx = 1
    for idx, row in enumerate(all_rows[:25], start=1):
        non_empty = sum(1 for c in row if c.strip())
        if non_empty >= 2:
            detected_header_idx = idx
            break
    else:
        for idx, row in enumerate(all_rows[:25], start=1):
            if any(c.strip() for c in row):
                detected_header_idx = idx
                break

    chosen_header = header_row if (header_row is not None and 1 <= header_row <= max(1, len(all_rows))) else detected_header_idx

    if not all_rows or chosen_header > len(all_rows):
        return {
            "encoding": encoding,
            "delimiter": delimiter,
            "header_row": 1,
            "headers": [],
            "data_rows": [],
            "preview_rows": [],
            "total_data_rows": 0,
        }

    raw_headers = all_rows[chosen_header - 1]
    max_cols = max((len(r) for r in all_rows[chosen_header - 1 :]), default=len(raw_headers))
    headers: list[str] = []
    for col_i in range(max_cols):
        h = raw_headers[col_i].strip() if col_i < len(raw_headers) else ""
        headers.append(h or f"Column {col_i + 1}")

    data_rows: list[tuple[int, list[str]]] = []
    for file_row_num, row in enumerate(all_rows[chosen_header:], start=chosen_header + 1):
        if not any(c.strip() for c in row):
            continue
        padded = [row[i].strip() if i < len(row) else "" for i in range(len(headers))]
        data_rows.append((file_row_num, padded))

    return {
        "encoding": encoding,
        "delimiter": delimiter,
        "header_row": chosen_header,
        "headers": headers,
        "data_rows": data_rows,
        "preview_rows": [r for _, r in data_rows[:10]],
        "total_data_rows": len(data_rows),
    }


def _norm_header(text: str) -> str:
    return _NORM_RE.sub(" ", text.lower()).strip()


def suggest_column_mapping(
    headers: list[str],
    custom_defs: list[CustomFieldDefinition],
) -> dict[str, str]:
    """Auto-suggest mapping target per column index ('0', '1', ...) by exact & fuzzy header similarity."""
    candidates: list[tuple[str, str]] = []
    for target, aliases in CORE_FIELD_ALIASES.items():
        for al in aliases:
            candidates.append((_norm_header(al), target))
    for defn in custom_defs:
        candidates.append((_norm_header(defn.label), f"cf:{defn.id}"))
        candidates.append((_norm_header(defn.field_key), f"cf:{defn.id}"))

    used_targets: set[str] = set()
    suggested: dict[str, str] = {}

    for idx, header in enumerate(headers):
        nh = _norm_header(header)
        if not nh:
            suggested[str(idx)] = "ignore"
            continue

        best_target = "ignore"
        best_score = 0.0
        for alias_norm, target in candidates:
            if target in used_targets:
                continue
            if nh == alias_norm:
                best_target = target
                best_score = 1.0
                break
            score = difflib.SequenceMatcher(None, nh, alias_norm).ratio()
            if score > best_score:
                best_score = score
                best_target = target

        if best_score >= 0.76 and best_target != "ignore":
            suggested[str(idx)] = best_target
            used_targets.add(best_target)
        else:
            suggested[str(idx)] = "ignore"

    return suggested


def list_saved_mappings(db: Session) -> list[ImportMapping]:
    return list(db.execute(select(ImportMapping).order_by(ImportMapping.name.asc())).scalars().all())


def save_named_mapping(
    db: Session,
    *,
    name: str,
    headers: list[str],
    col_mapping: dict[str, str],
    user: User,
) -> ImportMapping:
    """Save or update a reusable header-name -> field-target mapping template."""
    clean_name = (name or "").strip()[:120]
    if not clean_name:
        raise ValueError("Mapping name is required.")

    by_header = {
        _norm_header(headers[int(col_idx)]): target
        for col_idx, target in col_mapping.items()
        if col_idx.isdigit() and int(col_idx) < len(headers) and target != "ignore"
    }
    payload_json = json.dumps(by_header)

    existing = db.execute(
        select(ImportMapping).where(func.lower(ImportMapping.name) == clean_name.lower())
    ).scalar_one_or_none()
    if existing is not None:
        existing.mapping_json = payload_json
        record = existing
    else:
        record = ImportMapping(
            name=clean_name,
            mapping_json=payload_json,
            created_by=user.id,
        )
        db.add(record)

    db.commit()
    db.refresh(record)
    return record


def apply_saved_mapping_to_headers(mapping_record: ImportMapping, headers: list[str]) -> dict[str, str]:
    """Match a saved ImportMapping's normalized header dictionary against current file headers."""
    try:
        by_header = json.loads(mapping_record.mapping_json)
    except ValueError:
        by_header = {}
    result: dict[str, str] = {}
    for idx, h in enumerate(headers):
        nh = _norm_header(h)
        result[str(idx)] = by_header.get(nh, "ignore")
    return result


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_flexible_import_date(raw: str, *, date_format: str = "mdy") -> date:
    """Parse common spreadsheet date formats honoring MM/DD/YYYY ('mdy') or DD/MM/YYYY ('dmy')."""
    clean = raw.strip()
    is_dmy = str(date_format or "mdy").lower() == "dmy"
    slash_fmts = ("%d/%m/%Y", "%d/%m/%y") if is_dmy else ("%m/%d/%Y", "%m/%d/%y")
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d-%b-%Y", *slash_fmts):
        try:
            return datetime.strptime(clean, fmt).date()
        except ValueError:
            continue
    if re.fullmatch(r"\d{4}-\d{2}", clean):
        return date.fromisoformat(f"{clean}-01")
    if re.fullmatch(r"\d{4}", clean):
        return date(int(clean), 1, 1)
    expected_fmt = "DD/MM/YYYY" if is_dmy else "MM/DD/YYYY"
    if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{2,4}", clean):
        other = "month-first (MM/DD/YYYY)" if is_dmy else "day-first (DD/MM/YYYY)"
        raise ValueError(
            f"Unrecognized date '{clean}' for {expected_fmt} "
            f"(if your spreadsheet uses {other} dates, change Date order in Step 2)."
        )
    raise ValueError(f"Unrecognized date '{clean}' (expected YYYY-MM-DD or {expected_fmt}).")


def _normalize_multivalue(raw: str, delim: str) -> str:
    if not raw or not delim or delim not in raw:
        return raw.strip()
    parts = [p.strip() for p in raw.split(delim) if p.strip()]
    return ", ".join(parts)


def validate_and_dry_run(
    db: Session,
    config: AppConfig,
    *,
    meta: dict[str, Any],
) -> DryRunPlan:
    """Run Step 3 validation and Step 4 dry-run planning across all spreadsheet rows."""
    raw_path = _staging_dir(config) / meta["raw_file"]
    parsed = parse_staged_spreadsheet(
        raw_path,
        encoding_override=meta.get("encoding"),
        delimiter_override=meta.get("delimiter"),
        header_row=int(meta.get("header_row") or 1),
    )
    headers: list[str] = parsed["headers"]
    data_rows: list[tuple[int, list[str]]] = parsed["data_rows"]
    col_mapping: dict[str, str] = meta.get("mapping") or {}
    mode: str = meta.get("mode") or "skip"
    mv_delim: str = meta.get("multi_value_delimiter") or ";"
    date_format: str = "dmy" if str(meta.get("date_format") or "mdy").lower() == "dmy" else "mdy"
    image_folder_str: str = (meta.get("image_folder") or "").strip()
    auto_create_locations = bool(meta.get("auto_create_locations", True))
    auto_add_choices = bool(meta.get("auto_add_choices", True))

    custom_defs = {d.id: d for d in list_custom_field_definitions(db)}
    core_max_lens = {k: mlen for k, _, mlen in CORE_IMPORT_FIELDS}

    # Existing accession numbers in DB (lowercased -> object id); id-only query keeps large collections fast
    existing_by_acc: dict[str, int] = {
        acc.lower(): oid
        for oid, acc in db.execute(select(CollectionObject.id, CollectionObject.accession_number)).all()
    }

    # Existing active locations (lowercased full_path and name -> Location)
    active_locs = list(
        db.execute(select(Location).where(Location.is_active.is_(True))).scalars().all()
    )
    loc_lookup: dict[str, Location] = {}
    for loc in active_locs:
        loc_lookup[loc.full_path.lower()] = loc
        loc_lookup.setdefault(loc.name.lower(), loc)

    image_dir: Path | None = None
    issues: list[ValidationIssue] = []
    if image_folder_str:
        candidate_dir = Path(image_folder_str).expanduser().resolve()
        if candidate_dir.is_dir():
            image_dir = candidate_dir
        else:
            issues.append(
                ValidationIssue(
                    row_number=0,
                    accession_number="",
                    column="Image folder",
                    severity="warning",
                    message=f"Image folder '{image_folder_str}' was not found on this computer; image linking will be skipped.",
                )
            )

    mapped_targets = set(col_mapping.values())
    target_labels = {k: label for k, label, _ in CORE_IMPORT_FIELDS}
    for defn in custom_defs.values():
        target_labels[f"cf:{defn.id}"] = defn.label
    columns_by_target: dict[str, list[str]] = {}
    for idx_str, target in col_mapping.items():
        if target in ("", "ignore", "special:image_filenames") or not idx_str.isdigit():
            continue
        if int(idx_str) < len(headers):
            columns_by_target.setdefault(target, []).append(headers[int(idx_str)])
    for target, cols in columns_by_target.items():
        if len(cols) > 1:
            issues.append(
                ValidationIssue(
                    row_number=0,
                    accession_number="",
                    column="Mapping",
                    severity="error",
                    message=(
                        f"{len(cols)} columns ({', '.join(cols)}) are mapped to "
                        f"'{target_labels.get(target, target)}'. Map each field from only one column."
                    ),
                )
            )
    warned_new_choices: set[tuple[int, str]] = set()
    if "core:accession_number" not in mapped_targets:
        issues.append(
            ValidationIssue(
                row_number=0,
                accession_number="",
                column="Mapping",
                severity="error",
                message="You must map a column to Accession #.",
            )
        )
    if mode != "update" and "core:title" not in mapped_targets:
        issues.append(
            ValidationIssue(
                row_number=0,
                accession_number="",
                column="Mapping",
                severity="error",
                message="You must map a column to Title when creating new objects.",
            )
        )

    seen_acc_in_file: dict[str, int] = {}
    prepared_rows: list[dict[str, Any]] = []
    new_locations_set: dict[str, str] = {}

    from app.services.vocabulary_service import (
        CONTROLLED_FIELD_MAP,
        CUSTOM_FIELD_PREFIX,
        validate_and_normalize_strict_vocabulary_value,
    )

    to_create = 0
    to_update = 0
    to_skip = 0

    for row_num, cells in data_rows:
        row_core: dict[str, str] = {}
        row_cf: dict[int, tuple[str | None, Decimal | None, date | None, str | None]] = {}
        row_images: list[Path] = []
        row_has_error = False
        acc_for_report = ""

        # First extract accession_number for clear issue reporting
        for idx_str, target in col_mapping.items():
            if target == "core:accession_number" and idx_str.isdigit() and int(idx_str) < len(cells):
                acc_for_report = cells[int(idx_str)].strip()
                break

        for idx_str, target in col_mapping.items():
            if not idx_str.isdigit() or target in ("", "ignore"):
                continue
            col_i = int(idx_str)
            if col_i >= len(cells):
                continue
            raw_val = cells[col_i].strip()
            col_header = headers[col_i]

            if target.startswith("core:"):
                if target in ("core:medium", "core:keywords") and raw_val:
                    raw_val = _normalize_multivalue(raw_val, mv_delim)
                core_key = target[5:]
                if raw_val and core_key in CONTROLLED_FIELD_MAP:
                    try:
                        norm_val = validate_and_normalize_strict_vocabulary_value(
                            db, target_field=core_key, raw_value=raw_val
                        )
                        if norm_val is not None:
                            raw_val = norm_val
                    except ValueError as exc:
                        issues.append(
                            ValidationIssue(
                                row_number=row_num,
                                accession_number=acc_for_report,
                                column=col_header,
                                severity="error",
                                message=str(exc),
                            )
                        )
                        row_has_error = True
                max_len = core_max_lens.get(target)
                if max_len is not None and len(raw_val) > max_len:
                    issues.append(
                        ValidationIssue(
                            row_number=row_num,
                            accession_number=acc_for_report,
                            column=col_header,
                            severity="error",
                            message=f"Value is {len(raw_val)} characters (maximum is {max_len}).",
                        )
                    )
                    row_has_error = True
                row_core[core_key] = raw_val

            elif target.startswith("cf:"):
                if not raw_val:
                    continue
                try:
                    fid = int(target[3:])
                except ValueError:
                    continue
                defn = custom_defs.get(fid)
                if defn is None:
                    continue

                if defn.field_type == "text":
                    if len(raw_val) > 1000:
                        issues.append(
                            ValidationIssue(
                                row_number=row_num,
                                accession_number=acc_for_report,
                                column=col_header,
                                severity="error",
                                message="Custom text value exceeds 1,000 characters.",
                            )
                        )
                        row_has_error = True
                    else:
                        try:
                            norm_cf = validate_and_normalize_strict_vocabulary_value(
                                db,
                                target_field=f"{CUSTOM_FIELD_PREFIX}{fid}",
                                raw_value=raw_val,
                            )
                            row_cf[fid] = (norm_cf or raw_val, None, None, None)
                        except ValueError as exc:
                            issues.append(
                                ValidationIssue(
                                    row_number=row_num,
                                    accession_number=acc_for_report,
                                    column=col_header,
                                    severity="error",
                                    message=str(exc),
                                )
                            )
                            row_has_error = True
                elif defn.field_type == "number":
                    try:
                        dec = Decimal(raw_val.replace(",", ""))
                        row_cf[fid] = (None, dec, None, None)
                    except InvalidOperation:
                        issues.append(
                            ValidationIssue(
                                row_number=row_num,
                                accession_number=acc_for_report,
                                column=col_header,
                                severity="error",
                                message=f"'{raw_val}' is not a valid number for {defn.label}.",
                            )
                        )
                        row_has_error = True
                elif defn.field_type == "date":
                    try:
                        dt = _parse_flexible_import_date(raw_val, date_format=date_format)
                        row_cf[fid] = (None, None, dt, None)
                    except ValueError as exc:
                        issues.append(
                            ValidationIssue(
                                row_number=row_num,
                                accession_number=acc_for_report,
                                column=col_header,
                                severity="error",
                                message=str(exc),
                            )
                        )
                        row_has_error = True
                elif defn.field_type == "choice":
                    allowed = get_custom_field_choices(defn)
                    if allowed and raw_val not in allowed:
                        if auto_add_choices:
                            row_cf[fid] = (raw_val[:1000], None, None, raw_val[:1000])
                            if (fid, raw_val) in warned_new_choices:
                                continue
                            warned_new_choices.add((fid, raw_val))
                            issues.append(
                                ValidationIssue(
                                    row_number=row_num,
                                    accession_number=acc_for_report,
                                    column=col_header,
                                    severity="warning",
                                    message=f"New option '{raw_val}' will be added to {defn.label}.",
                                )
                            )
                        else:
                            issues.append(
                                ValidationIssue(
                                    row_number=row_num,
                                    accession_number=acc_for_report,
                                    column=col_header,
                                    severity="error",
                                    message=f"'{raw_val}' is not an allowed option for {defn.label}.",
                                )
                            )
                            row_has_error = True
                    else:
                        row_cf[fid] = (raw_val[:1000], None, None, None)

            elif target == "special:image_filenames" and raw_val and image_dir is not None:
                fnames = [p.strip() for p in re.split(r"[;,\n]+", raw_val) if p.strip()]
                for fn in fnames:
                    safe_rel = Path(fn).name
                    candidate_file = (image_dir / safe_rel).resolve()
                    if candidate_file.parent == image_dir and candidate_file.is_file():
                        row_images.append(candidate_file)
                    else:
                        issues.append(
                            ValidationIssue(
                                row_number=row_num,
                                accession_number=acc_for_report,
                                column=col_header,
                                severity="warning",
                                message=f"Image file '{safe_rel}' was not found in folder.",
                            )
                        )

        acc_val = row_core.get("accession_number", "").strip()
        title_val = row_core.get("title", "").strip()

        if not acc_val:
            issues.append(
                ValidationIssue(
                    row_number=row_num,
                    accession_number="",
                    column="Accession #",
                    severity="error",
                    message="Missing required Accession #.",
                )
            )
            row_has_error = True
        else:
            acc_key = acc_val.lower()
            if acc_key in seen_acc_in_file:
                issues.append(
                    ValidationIssue(
                        row_number=row_num,
                        accession_number=acc_val,
                        column="Accession #",
                        severity="error",
                        message=f"Duplicate Accession # '{acc_val}' within spreadsheet (first seen on row {seen_acc_in_file[acc_key]}).",
                    )
                )
                row_has_error = True
            else:
                seen_acc_in_file[acc_key] = row_num

        existing_id = existing_by_acc.get(acc_val.lower()) if acc_val else None

        if existing_id is None and not title_val:
            issues.append(
                ValidationIssue(
                    row_number=row_num,
                    accession_number=acc_val,
                    column="Title",
                    severity="error",
                    message="Missing required Title for new object.",
                )
            )
            row_has_error = True

        # Accession date validation if present
        parsed_acc_date: date | None = None
        if row_core.get("accession_date"):
            try:
                parsed_acc_date = _parse_flexible_import_date(row_core["accession_date"], date_format=date_format)
            except ValueError as exc:
                issues.append(
                    ValidationIssue(
                        row_number=row_num,
                        accession_number=acc_val,
                        column="Accession date",
                        severity="error",
                        message=str(exc),
                    )
                )
                row_has_error = True

        # Date year extraction validation if date_display present
        if row_core.get("date_display"):
            try:
                parse_date_years(row_core["date_display"])
            except ValueError as exc:
                issues.append(
                    ValidationIssue(
                        row_number=row_num,
                        accession_number=acc_val,
                        column="Date",
                        severity="error",
                        message=str(exc),
                    )
                )
                row_has_error = True

        # Location resolution
        loc_raw = row_core.get("current_location", "").strip()
        resolved_loc_id: int | None = None
        new_loc_path: str | None = None
        if loc_raw:
            matched_loc = loc_lookup.get(loc_raw.lower())
            if matched_loc is not None:
                resolved_loc_id = matched_loc.id
            elif auto_create_locations:
                new_loc_path = loc_raw
                if loc_raw.lower() not in new_locations_set:
                    new_locations_set[loc_raw.lower()] = loc_raw
                    issues.append(
                        ValidationIssue(
                            row_number=row_num,
                            accession_number=acc_val,
                            column="Current location",
                            severity="warning",
                            message=f"Location '{loc_raw}' will be created automatically.",
                        )
                    )
            else:
                issues.append(
                    ValidationIssue(
                        row_number=row_num,
                        accession_number=acc_val,
                        column="Current location",
                        severity="error",
                        message=f"Unknown location '{loc_raw}' (enable auto-create locations or fix name).",
                    )
                )
                row_has_error = True

        if existing_id is not None and mode == "create_new":
            issues.append(
                ValidationIssue(
                    row_number=row_num,
                    accession_number=acc_val,
                    column="Accession #",
                    severity="error",
                    message=f"Accession # '{acc_val}' already exists in collection (choose Skip or Update mode, or fix number).",
                )
            )
            row_has_error = True

        if row_has_error:
            action = "error"
        elif existing_id is not None:
            if mode == "skip":
                action = "skip"
                to_skip += 1
            else:
                action = "update"
                to_update += 1
        else:
            action = "create"
            to_create += 1

        prepared_rows.append(
            {
                "row_number": row_num,
                "action": action,
                "existing_id": existing_id,
                "core": row_core,
                "accession_date_parsed": parsed_acc_date,
                "cf": row_cf,
                "resolved_loc_id": resolved_loc_id,
                "new_loc_path": new_loc_path,
                "image_files": row_images,
            }
        )

    error_count = sum(1 for iss in issues if iss.severity == "error")
    warning_count = sum(1 for iss in issues if iss.severity == "warning")

    return DryRunPlan(
        total_rows=len(data_rows),
        to_create=to_create,
        to_update=to_update,
        to_skip=to_skip,
        error_count=error_count,
        warning_count=warning_count,
        issues=issues,
        prepared_rows=prepared_rows,
        new_locations=list(new_locations_set.values()),
    )


def build_error_report_csv(issues: list[ValidationIssue]) -> bytes:
    """Serialize validation errors and warnings as a UTF-8 BOM CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["row_number", "accession_number", "column", "severity", "message"])
    for iss in issues:
        writer.writerow([
            sanitize_csv_cell(iss.row_number),
            sanitize_csv_cell(iss.accession_number),
            sanitize_csv_cell(iss.column),
            sanitize_csv_cell(iss.severity),
            sanitize_csv_cell(iss.message),
        ])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _ensure_location_hierarchy(db: Session, full_path_raw: str) -> Location:
    """Resolve or create nested Location nodes from a '>' or '/' separated path inside the active transaction."""
    parts = [p.strip() for p in re.split(r"\s*>\s*", full_path_raw) if p.strip()]
    if not parts:
        parts = [full_path_raw.strip()]

    parent: Location | None = None
    current_path = ""
    for part in parts:
        current_path = f"{parent.full_path} > {part}" if parent else part
        loc = db.execute(
            select(Location).where(func.lower(Location.full_path) == current_path.lower())
        ).scalar_one_or_none()
        if loc is None:
            loc = Location(
                name=part[:120],
                full_path=current_path[:500],
                parent_id=parent.id if parent else None,
                is_active=True,
            )
            db.add(loc)
            db.flush()
        elif not loc.is_active:
            loc.is_active = True
        parent = loc

    assert parent is not None
    return parent


def _snapshot_object_state(obj: CollectionObject) -> str:
    """Capture complete prior state of an object before an import update so undo can restore it."""
    core_keys = [
        "accession_number",
        "accession_date",
        "title",
        "object_type",
        "description",
        "maker",
        "date_display",
        "date_start",
        "date_end",
        "medium",
        "dimensions",
        "condition",
        "condition_notes",
        "provenance",
        "credit_line",
        "keywords",
        "notes",
        "status",
        "current_location_id",
    ]
    core_snap = {
        k: (getattr(obj, k).isoformat() if isinstance(getattr(obj, k), date) else getattr(obj, k))
        for k in core_keys
    }
    cf_snap = [
        {
            "field_id": cv.field_id,
            "value_text": cv.value_text,
            "value_number": str(cv.value_number) if cv.value_number is not None else None,
            "value_date": cv.value_date.isoformat() if cv.value_date is not None else None,
        }
        for cv in obj.custom_values
    ]
    return json.dumps(
        {
            "core": core_snap,
            "custom_values": cf_snap,
            "image_ids": [im.id for im in obj.images],
            "version_after": obj.version + 1,
        }
    )


def _attach_import_image_in_tx(
    db: Session,
    config: AppConfig,
    *,
    obj: CollectionObject,
    img_path: Path,
    make_primary: bool,
    user: User,
    written_files: list[Path],
) -> None:
    """Copy and thumbnail an image inside the active transaction without intermediate commits."""
    import hashlib as _hl
    from PIL import Image, ImageOps, UnidentifiedImageError

    data_bytes = img_path.read_bytes()
    try:
        with Image.open(io.BytesIO(data_bytes)) as raw_img:
            raw_img.verify()
        with Image.open(io.BytesIO(data_bytes)) as opened:
            ext, mime = resolve_detected_image_format(opened.format)
            transposed = ImageOps.exif_transpose(opened)
            width, height = transposed.size
            thumb = transposed.copy()
            if thumb.mode not in ("RGB", "RGBA"):
                thumb = thumb.convert("RGB")
            thumb.thumbnail((240, 240))
            tbuf = io.BytesIO()
            thumb.save(tbuf, format="PNG")
            thumb_bytes = tbuf.getvalue()
    except Image.DecompressionBombError as exc:
        raise ValueError(f"'{img_path.name}' dimensions exceed the maximum safe pixel limit.") from exc
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError(f"'{img_path.name}' is not a valid image.") from exc

    uid = uuid.uuid4().hex[:12]
    img_rel = f"images/{obj.id}_{uid}{ext}"
    thumb_rel = f"thumbs/{obj.id}_{uid}_thumb.png"
    img_abs = config.media_dir / img_rel
    thumb_abs = config.media_dir / thumb_rel

    img_abs.write_bytes(data_bytes)
    written_files.append(img_abs)
    thumb_abs.write_bytes(thumb_bytes)
    written_files.append(thumb_abs)

    existing_count = db.execute(
        select(func.count(ObjectImage.id)).where(ObjectImage.object_id == obj.id)
    ).scalar_one()

    db.add(
        ObjectImage(
            object_id=obj.id,
            file_path=img_rel,
            thumb_path=thumb_rel,
            original_filename=img_path.name[:255],
            mime_type=mime,
            file_size=len(data_bytes),
            sha256=_hl.sha256(data_bytes).hexdigest(),
            width=width,
            height=height,
            sort_order=int(existing_count),
            is_primary=(make_primary and existing_count == 0),
            uploaded_by=user.id,
        )
    )


def commit_import_session(
    db: Session,
    config: AppConfig,
    *,
    token: str,
    user: User,
) -> ImportJob:
    """Commit all valid rows from an import session inside a single database transaction."""
    meta = load_import_session_meta(config, token)
    plan = validate_and_dry_run(db, config, meta=meta)
    skip_errors = bool(meta.get("skip_error_rows", False))

    if plan.error_count > 0 and not skip_errors:
        raise ValueError(
            f"Cannot commit import with {plan.error_count} error(s). "
            "Fix the spreadsheet or check 'Skip rows with errors'."
        )

    written_files: list[Path] = []
    now = utcnow()
    custom_defs = {d.id: d for d in list_custom_field_definitions(db)}

    try:
        job = ImportJob(
            filename=meta["filename"],
            mode=meta.get("mode") or "skip",
            status="committed",
            created_count=0,
            updated_count=0,
            skipped_count=0,
            created_by=user.id,
            created_at=now,
        )
        db.add(job)
        db.flush()

        created_cnt = 0
        updated_cnt = 0
        skipped_cnt = 0

        for row in plan.prepared_rows:
            action = row["action"]
            if action in ("skip", "error"):
                skipped_cnt += 1
                continue

            loc_id = row["resolved_loc_id"]
            if loc_id is None and row["new_loc_path"]:
                created_loc = _ensure_location_hierarchy(db, row["new_loc_path"])
                loc_id = created_loc.id

            core_in: dict[str, str] = row["core"]

            # Extend custom choice definitions if needed
            for fid, (_, _, _, new_choice) in row["cf"].items():
                if new_choice and fid in custom_defs:
                    defn = custom_defs[fid]
                    choices = get_custom_field_choices(defn)
                    if new_choice not in choices:
                        choices.append(new_choice)
                        defn.choices_json = json.dumps(choices)

            if action == "create":
                d_start, d_end = parse_date_years(core_in.get("date_display"))
                client_id_val = None
                raw_client_name = (core_in.get("client_name") or "").strip()
                if raw_client_name:
                    cl_obj = get_or_create_client_by_name(
                        db, name=raw_client_name, user=user, auto_commit=False
                    )
                    client_id_val = cl_obj.id
                obj = CollectionObject(
                    accession_number=core_in["accession_number"].strip(),
                    accession_date=row.get("accession_date_parsed"),
                    client_id=client_id_val,
                    client_reference=core_in.get("client_reference") or None,
                    title=core_in["title"].strip(),
                    object_type=core_in.get("object_type") or None,
                    description=core_in.get("description") or None,
                    maker=core_in.get("maker") or None,
                    date_display=core_in.get("date_display") or None,
                    date_start=d_start,
                    date_end=d_end,
                    medium=core_in.get("medium") or None,
                    dimensions=core_in.get("dimensions") or None,
                    condition=core_in.get("condition") or None,
                    condition_notes=core_in.get("condition_notes") or None,
                    provenance=core_in.get("provenance") or None,
                    credit_line=core_in.get("credit_line") or None,
                    keywords=core_in.get("keywords") or None,
                    notes=core_in.get("notes") or None,
                    status=core_in.get("status") or "Intake / Pending",
                    current_location_id=loc_id,
                    version=1,
                    created_at=now,
                    created_by=user.id,
                    updated_at=now,
                    updated_by=user.id,
                )
                db.add(obj)
                db.flush()

                if loc_id is not None:
                    loc_obj = db.get(Location, loc_id)
                    if loc_obj is not None:
                        db.add(
                            LocationHistory(
                                object_id=obj.id,
                                from_location_id=None,
                                to_location_id=loc_obj.id,
                                from_location_text=None,
                                to_location_text=loc_obj.full_path,
                                moved_by=user.id,
                                moved_at=now,
                                reason=f"Spreadsheet import ({meta['filename']})",
                            )
                        )

                for fid, (vt, vn, vd, _) in row["cf"].items():
                    db.add(
                        CustomFieldValue(
                            object_id=obj.id,
                            field_id=fid,
                            value_text=vt,
                            value_number=vn,
                            value_date=vd,
                        )
                    )

                for img_i, img_file in enumerate(row["image_files"]):
                    _attach_import_image_in_tx(
                        db,
                        config,
                        obj=obj,
                        img_path=img_file,
                        make_primary=(img_i == 0),
                        user=user,
                        written_files=written_files,
                    )
                db.flush()
                imported_img_ids = [im.id for im in obj.images]

                db.add(
                    ImportJobRow(
                        job_id=job.id,
                        object_id=obj.id,
                        operation="created",
                        previous_state_json=json.dumps(
                            {
                                "imported_image_ids": imported_img_ids,
                                "version_after": 1,
                            }
                        ),
                    )
                )
                log_audit_event(
                    db,
                    user=user,
                    entity_type="object",
                    entity_id=obj.id,
                    action="create",
                    summary=f"Created by spreadsheet import '{meta['filename']}' (import #{job.id})",
                )
                created_cnt += 1

            elif action == "update":
                obj = db.execute(
                    select(CollectionObject)
                    .options(
                        selectinload(CollectionObject.custom_values),
                        selectinload(CollectionObject.current_location),
                        selectinload(CollectionObject.images),
                    )
                    .where(CollectionObject.id == row["existing_id"])
                ).scalar_one()

                prior_snapshot = _snapshot_object_state(obj)
                prior_core = json.loads(prior_snapshot)["core"]

                updatable_fields = [
                    "client_reference",
                    "title",
                    "object_type",
                    "description",
                    "maker",
                    "date_display",
                    "medium",
                    "dimensions",
                    "condition",
                    "condition_notes",
                    "provenance",
                    "credit_line",
                    "keywords",
                    "notes",
                    "status",
                ]
                raw_client_name = (core_in.get("client_name") or "").strip()
                if raw_client_name:
                    cl_obj = get_or_create_client_by_name(
                        db, name=raw_client_name, user=user, auto_commit=False
                    )
                    obj.client_id = cl_obj.id
                if row.get("accession_date_parsed") is not None:
                    obj.accession_date = row["accession_date_parsed"]
                for fname in updatable_fields:
                    if fname in core_in and core_in[fname]:
                        setattr(obj, fname, core_in[fname])
                        if fname == "date_display":
                            ds, de = parse_date_years(core_in[fname])
                            obj.date_start, obj.date_end = ds, de

                if loc_id is not None and loc_id != obj.current_location_id:
                    old_loc_text = obj.current_location.full_path if obj.current_location else None
                    new_loc_obj = db.get(Location, loc_id)
                    if new_loc_obj is not None:
                        db.add(
                            LocationHistory(
                                object_id=obj.id,
                                from_location_id=obj.current_location_id,
                                to_location_id=new_loc_obj.id,
                                from_location_text=old_loc_text,
                                to_location_text=new_loc_obj.full_path,
                                moved_by=user.id,
                                moved_at=now,
                                reason=f"Spreadsheet import update ({meta['filename']})",
                            )
                        )
                        obj.current_location_id = new_loc_obj.id

                existing_cf = {cv.field_id: cv for cv in obj.custom_values}
                for fid, (vt, vn, vd, _) in row["cf"].items():
                    if fid in existing_cf:
                        cv = existing_cf[fid]
                        cv.value_text = vt
                        cv.value_number = vn
                        cv.value_date = vd
                    else:
                        db.add(
                            CustomFieldValue(
                                object_id=obj.id,
                                field_id=fid,
                                value_text=vt,
                                value_number=vn,
                                value_date=vd,
                            )
                        )

                for img_i, img_file in enumerate(row["image_files"]):
                    _attach_import_image_in_tx(
                        db,
                        config,
                        obj=obj,
                        img_path=img_file,
                        make_primary=(img_i == 0),
                        user=user,
                        written_files=written_files,
                    )
                db.flush()
                snap_data = json.loads(prior_snapshot)
                snap_data["post_image_ids"] = [im.id for im in obj.images]
                prior_snapshot_with_post = json.dumps(snap_data)

                obj.version += 1
                obj.updated_at = now
                obj.updated_by = user.id

                db.add(
                    ImportJobRow(
                        job_id=job.id,
                        object_id=obj.id,
                        operation="updated",
                        previous_state_json=prior_snapshot_with_post,
                    )
                )
                changes = {
                    k: {"old": prior_core.get(k), "new": getattr(obj, k)}
                    for k in updatable_fields + ["current_location_id"]
                    if prior_core.get(k) != getattr(obj, k)
                }
                log_audit_event(
                    db,
                    user=user,
                    entity_type="object",
                    entity_id=obj.id,
                    action="update",
                    summary=f"Updated by spreadsheet import '{meta['filename']}' (import #{job.id})",
                    changes=changes or None,
                )
                updated_cnt += 1

        job.created_count = created_cnt
        job.updated_count = updated_cnt
        job.skipped_count = skipped_cnt

        log_audit_event(
            db,
            user=user,
            entity_type="import",
            entity_id=job.id,
            action="import",
            summary=(
                f"Imported '{job.filename}' ({job.mode}): "
                f"{created_cnt} created, {updated_cnt} updated, {skipped_cnt} skipped"
            ),
        )
        db.commit()
        db.refresh(job)
    except Exception:
        db.rollback()
        for fpath in written_files:
            try:
                if fpath.is_file():
                    fpath.unlink()
            except OSError:
                pass
        raise

    # Clean up temporary staged files
    stage = _staging_dir(config)
    for p in (stage / f"{token}.json", stage / meta["raw_file"]):
        try:
            if p.is_file():
                p.unlink()
        except OSError:
            pass

    return job


def _expected_version_after(jrow: ImportJobRow) -> int | None:
    """Version an object had right after the import wrote it (None if unknown, e.g. legacy rows)."""
    if jrow.operation == "created":
        return 1
    if jrow.previous_state_json:
        try:
            val = json.loads(jrow.previous_state_json).get("version_after")
        except ValueError:
            return None
        return int(val) if val is not None else None
    return None


def _parse_job_row_state(jrow: ImportJobRow) -> dict[str, Any]:
    if not jrow.previous_state_json:
        return {}
    try:
        data = json.loads(jrow.previous_state_json)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def find_objects_edited_since_import(db: Session, job_id: int) -> list[CollectionObject]:
    """Objects touched by an import that were edited or gained attachments/links afterwards."""
    job = db.get(ImportJob, job_id)
    job_created_at = _as_utc(job.created_at) if job is not None else None
    job_rows = list(
        db.execute(select(ImportJobRow).where(ImportJobRow.job_id == job_id)).scalars().all()
    )
    row_by_oid: dict[int, ImportJobRow] = {}
    for r in job_rows:
        if r.object_id is not None:
            row_by_oid[r.object_id] = r
    if not row_by_oid:
        return []

    object_ids = list(row_by_oid)
    objs = list(
        db.execute(
            select(CollectionObject).where(CollectionObject.id.in_(object_ids))
        ).scalars().all()
    )
    if not objs:
        return []

    imgs_by_oid: dict[int, list[tuple[int, datetime | None]]] = {oid: [] for oid in object_ids}
    for im_id, oid, up_at in db.execute(
        select(ObjectImage.id, ObjectImage.object_id, ObjectImage.uploaded_at).where(
            ObjectImage.object_id.in_(object_ids)
        )
    ).all():
        imgs_by_oid[oid].append((im_id, _as_utc(up_at)))

    docs_by_oid: dict[int, list[datetime | None]] = {oid: [] for oid in object_ids}
    for oid, up_at in db.execute(
        select(ObjectDocument.object_id, ObjectDocument.uploaded_at).where(
            ObjectDocument.object_id.in_(object_ids)
        )
    ).all():
        docs_by_oid[oid].append(_as_utc(up_at))

    crs_by_oid: dict[int, list[datetime | None]] = {oid: [] for oid in object_ids}
    for oid, cr_at in db.execute(
        select(ConditionReport.object_id, ConditionReport.created_at).where(
            ConditionReport.object_id.in_(object_ids)
        )
    ).all():
        crs_by_oid[oid].append(_as_utc(cr_at))

    receipts_by_oid: dict[int, list[datetime | None]] = {oid: [] for oid in object_ids}
    for oid, rec_at in db.execute(
        select(CustodyReceipt.object_id, CustodyReceipt.created_at).where(
            CustodyReceipt.object_id.in_(object_ids)
        )
    ).all():
        receipts_by_oid[oid].append(_as_utc(rec_at))

    treatments_by_oid: dict[int, list[datetime | None]] = {oid: [] for oid in object_ids}
    for oid, tr_at in db.execute(
        select(TreatmentRecord.object_id, TreatmentRecord.created_at).where(
            TreatmentRecord.object_id.in_(object_ids)
        )
    ).all():
        treatments_by_oid[oid].append(_as_utc(tr_at))

    parts_by_oid: dict[int, list[datetime | None]] = {oid: [] for oid in object_ids}
    for parent_oid, cr_at in db.execute(
        select(CollectionObject.parent_object_id, CollectionObject.created_at).where(
            CollectionObject.parent_object_id.in_(object_ids)
        )
    ).all():
        if parent_oid is not None:
            parts_by_oid[parent_oid].append(_as_utc(cr_at))

    lists_by_oid: dict[int, list[datetime | None]] = {oid: [] for oid in object_ids}
    for oid, add_at in db.execute(
        select(ListItem.object_id, ListItem.added_at).where(
            ListItem.object_id.in_(object_ids)
        )
    ).all():
        lists_by_oid[oid].append(_as_utc(add_at))

    def _any_after(timestamps: list[datetime | None]) -> bool:
        if job_created_at is None:
            return False
        return any(ts is not None and ts > job_created_at for ts in timestamps)

    edited: list[CollectionObject] = []
    for o in objs:
        jrow = row_by_oid[o.id]
        state = _parse_job_row_state(jrow)
        expected_ver = _expected_version_after(jrow)
        if expected_ver is not None and o.version != expected_ver:
            edited.append(o)
            continue

        if jrow.operation == "created":
            if "imported_image_ids" in state:
                known_imgs = set(state["imported_image_ids"])
                has_new_img = any(im_id not in known_imgs for im_id, _ in imgs_by_oid[o.id])
            else:
                has_new_img = _any_after([ts for _, ts in imgs_by_oid[o.id]])
            if (
                has_new_img
                or docs_by_oid[o.id]
                or crs_by_oid[o.id]
                or receipts_by_oid[o.id]
                or treatments_by_oid[o.id]
                or parts_by_oid[o.id]
                or lists_by_oid[o.id]
            ):
                edited.append(o)
        elif jrow.operation == "updated":
            if "post_image_ids" in state:
                known_imgs = set(state["post_image_ids"])
                has_new_img = any(im_id not in known_imgs for im_id, _ in imgs_by_oid[o.id])
            else:
                has_new_img = _any_after([ts for _, ts in imgs_by_oid[o.id]])
            if (
                has_new_img
                or _any_after(docs_by_oid[o.id])
                or _any_after(crs_by_oid[o.id])
                or _any_after(receipts_by_oid[o.id])
                or _any_after(treatments_by_oid[o.id])
                or _any_after(parts_by_oid[o.id])
                or _any_after(lists_by_oid[o.id])
            ):
                edited.append(o)

    return edited


def list_import_jobs(db: Session, limit: int = 50) -> list[tuple[ImportJob, str, int]]:
    """Return past import jobs with the user's display name and count of objects edited since import."""
    rows = db.execute(
        select(ImportJob, User)
        .outerjoin(User, User.id == ImportJob.created_by)
        .order_by(ImportJob.created_at.desc(), ImportJob.id.desc())
        .limit(limit)
    ).all()
    result: list[tuple[ImportJob, str, int]] = []
    for job, usr in rows:
        edited = len(find_objects_edited_since_import(db, job.id)) if job.status == "committed" else 0
        result.append((job, usr.display_name if usr else "System", edited))
    return result


def undo_import_job(
    db: Session,
    config: AppConfig,
    *,
    job_id: int,
    user: User,
    confirm_discard_edits: bool = False,
) -> ImportJob:
    """Atomically undo a committed import job: delete created objects and restore updated objects.

    If objects were edited after the import, undo is refused unless ``confirm_discard_edits`` is set,
    so later work is never thrown away silently.
    """
    job = db.get(ImportJob, job_id)
    if job is None:
        raise LookupError("Import job not found.")
    if job.status != "committed":
        raise ValueError("This import job has already been undone.")

    job_rows = list(
        db.execute(
            select(ImportJobRow)
            .where(ImportJobRow.job_id == job.id)
            .order_by(ImportJobRow.id.desc())
        ).scalars().all()
    )

    edited = find_objects_edited_since_import(db, job.id)
    if edited and not confirm_discard_edits:
        sample = ", ".join(o.accession_number for o in edited[:5])
        more = f" and {len(edited) - 5} more" if len(edited) > 5 else ""
        raise ValueError(
            f"{len(edited)} object(s) from this import were edited or had photos, documents, "
            f"condition reports, parts, or list memberships added afterwards ({sample}{more}). "
            "Undoing will discard those later edits. Tick the confirmation box to undo anyway."
        )

    disk_files_to_remove: list[Path] = []
    now = utcnow()

    for jrow in job_rows:
        if jrow.object_id is None:
            continue

        if jrow.operation == "created":
            obj = db.execute(
                select(CollectionObject)
                .options(selectinload(CollectionObject.images), selectinload(CollectionObject.documents))
                .where(CollectionObject.id == jrow.object_id)
            ).scalar_one_or_none()
            if obj is not None:
                for im in obj.images:
                    disk_files_to_remove.append(config.media_dir / im.file_path)
                    disk_files_to_remove.append(config.media_dir / im.thumb_path)
                    disk_files_to_remove.append(config.media_dir / preview_rel_for_image(im.file_path))
                for doc in obj.documents:
                    disk_files_to_remove.append(config.media_dir / doc.file_path)
                log_audit_event(
                    db,
                    user=user,
                    entity_type="object",
                    entity_id=obj.id,
                    action="delete",
                    summary=f"Deleted by undo of import #{job.id} ('{job.filename}'): {obj.accession_number}",
                )
                db.delete(obj)

        elif jrow.operation == "updated" and jrow.previous_state_json:
            obj = db.execute(
                select(CollectionObject)
                .options(
                    selectinload(CollectionObject.custom_values),
                    selectinload(CollectionObject.images),
                    selectinload(CollectionObject.current_location),
                )
                .where(CollectionObject.id == jrow.object_id)
            ).scalar_one_or_none()
            if obj is None:
                continue
            snap = json.loads(jrow.previous_state_json)
            core_snap = snap.get("core", {})

            # Record a location move back to the pre-import location, if it changed
            old_loc_id = core_snap.get("current_location_id")
            if old_loc_id != obj.current_location_id:
                back_to = db.get(Location, old_loc_id) if old_loc_id else None
                db.add(
                    LocationHistory(
                        object_id=obj.id,
                        from_location_id=obj.current_location_id,
                        to_location_id=back_to.id if back_to else None,
                        from_location_text=obj.current_location.full_path if obj.current_location else None,
                        to_location_text=back_to.full_path if back_to else None,
                        moved_by=user.id,
                        moved_at=now,
                        reason=f"Undo of spreadsheet import #{job.id}",
                    )
                )

            for k, v in core_snap.items():
                if k == "accession_date" and isinstance(v, str) and v:
                    setattr(obj, k, date.fromisoformat(v))
                else:
                    setattr(obj, k, v)

            for cv in list(obj.custom_values):
                db.delete(cv)
            db.flush()

            for cv_data in snap.get("custom_values", []):
                db.add(
                    CustomFieldValue(
                        object_id=obj.id,
                        field_id=int(cv_data["field_id"]),
                        value_text=cv_data.get("value_text"),
                        value_number=Decimal(cv_data["value_number"]) if cv_data.get("value_number") is not None else None,
                        value_date=date.fromisoformat(cv_data["value_date"]) if cv_data.get("value_date") else None,
                    )
                )

            # Remove images the import attached to this existing object
            if "image_ids" in snap:
                keep_ids = set(snap["image_ids"])
                for im in list(obj.images):
                    if im.id not in keep_ids:
                        disk_files_to_remove.append(config.media_dir / im.file_path)
                        disk_files_to_remove.append(config.media_dir / im.thumb_path)
                        disk_files_to_remove.append(config.media_dir / preview_rel_for_image(im.file_path))
                        obj.images.remove(im)

            obj.version += 1
            obj.updated_at = now
            obj.updated_by = user.id
            log_audit_event(
                db,
                user=user,
                entity_type="object",
                entity_id=obj.id,
                action="update",
                summary=f"Restored to pre-import values by undo of import #{job.id} ('{job.filename}')",
            )

    job.status = "undone"
    job.undone_at = now

    log_audit_event(
        db,
        user=user,
        entity_type="import",
        entity_id=job.id,
        action="undo_import",
        summary=f"Undid import job #{job.id} ('{job.filename}')",
    )
    db.commit()
    db.refresh(job)

    for fpath in disk_files_to_remove:
        try:
            if fpath.is_file():
                fpath.unlink()
        except OSError:
            pass

    return job


STAGING_MAX_AGE_SECONDS = 24 * 60 * 60


def purge_stale_import_sessions(config: AppConfig, max_age_seconds: int = STAGING_MAX_AGE_SECONDS) -> int:
    """Delete abandoned staged upload files older than ``max_age_seconds``; returns files removed."""
    import time

    cutoff = time.time() - max_age_seconds
    removed = 0
    for p in _staging_dir(config).iterdir():
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except OSError:
            continue
    return removed
