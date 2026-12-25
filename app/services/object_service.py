"""Object CRUD, metadata search, custom fields (typed EAV), sorting/filtering, and optimistic locking."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import String, asc, cast, desc, func, or_, select, update
from sqlalchemy.orm import Session, selectinload

from app.config import AppConfig
from app.models import (
    CollectionObject,
    CustomFieldDefinition,
    CustomFieldValue,
    Exhibition,
    ExhibitionObject,
    ListItem,
    Loan,
    LoanObject,
    Location,
    LocationHistory,
    ObjectImage,
    ObjectList,
    RecentObjectView,
    User,
    utcnow,
)
from app.modules import MODULE_REGISTRY
from app.services.audit_service import log_audit_event
from app.services.search_service import build_object_search, escape_like

_YEAR_RE = re.compile(r"\b(1[0-9]{3}|20[0-9]{2})\b")
_YEAR_OR_DECADE_RE = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(s)?(?!\d)", re.IGNORECASE)
_SHORT_YEAR_RANGE_RE = re.compile(
    r"(?<!\d)(1[0-9]{3}|20[0-9]{2})\s*[-–—/]\s*(\d{2})(?!\d)(?!\s*[-–—/]\s*\d)"
)
_ERA_RANGE_RE = re.compile(
    r"(?<!\d)"
    r"(?P<pre1>A\.?\s*D\.?\s*)?(?P<y1>\d{1,4})\s*"
    r"(?P<era1>B\.?\s*C\.?\s*E\.?|B\.?\s*C\.?|C\.?\s*E\.?|A\.?\s*D\.?)?"
    r"\s*(?:[-–—/]|to)\s*"
    r"(?P<pre2>A\.?\s*D\.?\s*)?(?P<y2>\d{1,4})\s*"
    r"(?P<era2>B\.?\s*C\.?\s*E\.?|B\.?\s*C\.?|C\.?\s*E\.?|A\.?\s*D\.?)?"
    r"(?!\w)",
    re.IGNORECASE,
)
_ERA_DECADE_RE = re.compile(
    r"(?<!\d)(?P<y>\d{1,4})s\s*(?P<era>B\.?\s*C\.?\s*E\.?|B\.?\s*C\.?|C\.?\s*E\.?|A\.?\s*D\.?)(?!\w)",
    re.IGNORECASE,
)
_ERA_PREFIX_AD_RE = re.compile(
    r"(?<!\w)A\.?\s*D\.?\s*(?P<y>\d{1,4})(?!\d)",
    re.IGNORECASE,
)
_ERA_SINGLE_RE = re.compile(
    r"(?<!\d)(?P<y>\d{1,4})\s*(?P<era>B\.?\s*C\.?\s*E\.?|B\.?\s*C\.?|C\.?\s*E\.?|A\.?\s*D\.?)(?!\w)",
    re.IGNORECASE,
)
_SLUG_RE = re.compile(r"[^a-z0-9]+")

DEFAULT_STATUS_OPTIONS = [
    "In storage",
    "On view",
    "On loan",
]

DEFAULT_CONDITION_OPTIONS = [
    "Excellent",
    "Good",
    "Fair",
    "Poor",
]


class OptimisticLockError(Exception):
    """Raised when saving a record whose version no longer matches the database."""

    def __init__(
        self,
        *,
        current_object: CollectionObject,
        updated_by_name: str,
        updated_at: datetime,
    ) -> None:
        self.current_object = current_object
        self.updated_by_name = updated_by_name
        self.updated_at = updated_at
        ts_str = updated_at.strftime("%Y-%m-%d %H:%M UTC") if updated_at else "recently"
        msg = (
            f"This record was updated by {updated_by_name} at {ts_str} while you were editing. "
            "Review their changes before saving."
        )
        super().__init__(msg)
        self.message = msg


@dataclass
class ObjectSearchResult:
    """Paginated result set and sidebar counts for All Objects."""

    objects: list[CollectionObject]
    primary_thumbs: dict[int, str]
    custom_table_values: dict[tuple[int, int], str]
    match_hints: dict[int, str]
    total_collection_count: int
    filtered_count: int
    page: int
    per_page: int
    total_pages: int
    view_counts: dict[str, int]
    user_lists: list[tuple[ObjectList, int]]
    parsed_chips: list[dict[str, str]] = field(default_factory=list)


def _is_bce_marker(marker: str | None) -> bool:
    if not marker:
        return False
    norm = marker.upper().replace(".", "").replace(" ", "")
    return norm in ("BC", "BCE")


def _extract_display_year_span(date_display: str) -> tuple[int | None, int | None]:
    """Extract chronological (start_year, end_year) from common museum date notations."""
    text = date_display.strip()
    if not text:
        return None, None

    # 1. Explicit BCE/BC/CE/AD range (e.g. "1200-1150 BCE", "50 BCE - 20 CE", "100 B.C. to A.D. 50")
    for m in _ERA_RANGE_RE.finditer(text):
        pre1, era1, pre2, era2 = m.group("pre1"), m.group("era1"), m.group("pre2"), m.group("era2")
        if not (pre1 or era1 or pre2 or era2):
            continue
        eff1 = era1 or pre1 or era2 or pre2
        eff2 = era2 or pre2 or era1 or pre1
        y1 = -int(m.group("y1")) if _is_bce_marker(eff1) else int(m.group("y1"))
        y2 = -int(m.group("y2")) if _is_bce_marker(eff2) else int(m.group("y2"))
        return min(y1, y2), max(y1, y2)

    # 2. Decade with explicit BCE/BC/CE/AD (e.g. "500s BCE" -> -509..-500)
    m_edec = _ERA_DECADE_RE.search(text)
    if m_edec:
        base = int(m_edec.group("y"))
        if _is_bce_marker(m_edec.group("era")):
            return -(base + 9), -base
        return base, base + 9

    # 3. Single year with explicit BCE/BC/CE/AD (e.g. "1200 BCE", "c. 500 BC", "79 CE", "AD 79")
    m_esingle = _ERA_SINGLE_RE.search(text)
    if m_esingle:
        yr = int(m_esingle.group("y"))
        signed = -yr if _is_bce_marker(m_esingle.group("era")) else yr
        return signed, signed

    m_pad = _ERA_PREFIX_AD_RE.search(text)
    if m_pad:
        yr = int(m_pad.group("y"))
        return yr, yr

    # 4. Two-digit range shorthand (e.g. "1939-45", "1914–18", "c. 1880-85"), avoiding YYYY-MM(-DD)
    m_short = _SHORT_YEAR_RANGE_RE.search(text)
    if m_short:
        y1 = int(m_short.group(1))
        y2_two = int(m_short.group(2))
        if y2_two > (y1 % 100):
            return y1, (y1 // 100) * 100 + y2_two

    # 5. Four-digit years and decades, including "c1850", "ca.1850", "1850s", "1850s-1870s"
    spans: list[tuple[int, int]] = []
    for m_yr in _YEAR_OR_DECADE_RE.finditer(text):
        y = int(m_yr.group(1))
        is_decade = bool(m_yr.group(2))
        spans.append((y, y + 9 if is_decade else y))
    if spans:
        return min(lo for lo, _ in spans), max(hi for _, hi in spans)

    return None, None


def parse_date_years(
    date_display: str | None,
    date_start_raw: str | int | None = None,
    date_end_raw: str | int | None = None,
) -> tuple[int | None, int | None]:
    """Parse explicit start/end years or extract chronological years from date_display."""
    start_val: int | None = None
    end_val: int | None = None

    if date_start_raw not in (None, ""):
        try:
            start_val = int(str(date_start_raw).strip())
        except ValueError as exc:
            raise ValueError("Start year must be a whole number (e.g. 1890).") from exc

    if date_end_raw not in (None, ""):
        try:
            end_val = int(str(date_end_raw).strip())
        except ValueError as exc:
            raise ValueError("End year must be a whole number (e.g. 1895).") from exc

    if start_val is None and end_val is None and date_display:
        start_val, end_val = _extract_display_year_span(date_display)

    if start_val is not None and end_val is None:
        end_val = start_val
    if start_val is not None and end_val is not None and end_val < start_val:
        raise ValueError("End year cannot be earlier than start year.")

    return start_val, end_val


def list_custom_field_definitions(
    db: Session,
    *,
    table_only: bool = False,
) -> list[CustomFieldDefinition]:
    """Return custom field definitions ordered by sort_order and id."""
    stmt = select(CustomFieldDefinition)
    if table_only:
        stmt = stmt.where(CustomFieldDefinition.show_in_table.is_(True))
    stmt = stmt.order_by(CustomFieldDefinition.sort_order.asc(), CustomFieldDefinition.id.asc())
    return list(db.execute(stmt).scalars().all())


def get_custom_field_choices(defn: CustomFieldDefinition) -> list[str]:
    """Decode choices_json into a list of option strings."""
    if not defn.choices_json:
        return []
    try:
        parsed = json.loads(defn.choices_json)
        if isinstance(parsed, list):
            return [str(item) for item in parsed if str(item).strip()]
    except ValueError:
        pass
    return []


def create_custom_field_definition(
    db: Session,
    *,
    label: str,
    field_type: str,
    choices_raw: str | None = None,
    show_in_table: bool = False,
    user: User | None = None,
) -> CustomFieldDefinition:
    """Create a new custom metadata field definition (admin action)."""
    clean_label = (label or "").strip()
    if not clean_label:
        raise ValueError("Field label is required.")
    if len(clean_label) > 120:
        raise ValueError("Field label must be 120 characters or fewer.")

    clean_type = (field_type or "text").strip().lower()
    if clean_type not in {"text", "number", "date", "choice"}:
        raise ValueError("Field type must be text, number, date, or choice.")

    choices_json: str | None = None
    if clean_type == "choice":
        parts = [p.strip() for p in re.split(r"[,\n]+", choices_raw or "") if p.strip()]
        if not parts:
            raise ValueError("Choice fields require at least one option (comma-separated).")
        choices_json = json.dumps(parts)

    base_slug = _SLUG_RE.sub("_", clean_label.lower()).strip("_")[:60] or "custom_field"
    candidate = base_slug
    suffix = 2
    while db.execute(
        select(CustomFieldDefinition.id).where(CustomFieldDefinition.field_key == candidate)
    ).scalar_one_or_none() is not None:
        candidate = f"{base_slug}_{suffix}"
        suffix += 1

    max_order = db.execute(select(func.max(CustomFieldDefinition.sort_order))).scalar_one()
    next_order = (max_order + 1) if max_order is not None else 0

    defn = CustomFieldDefinition(
        field_key=candidate,
        label=clean_label,
        field_type=clean_type,
        choices_json=choices_json,
        show_in_table=show_in_table,
        sort_order=next_order,
    )
    db.add(defn)
    db.flush()

    log_audit_event(
        db,
        user=user,
        entity_type="custom_field",
        entity_id=defn.id,
        action="create",
        summary=f"Created custom field '{clean_label}' ({clean_type})",
    )
    db.commit()
    db.refresh(defn)
    return defn


def parse_custom_field_input(
    defn: CustomFieldDefinition,
    raw_value: str | None,
) -> tuple[str | None, Decimal | None, date | None]:
    """Validate and convert a raw form string into typed EAV columns."""
    clean = (raw_value or "").strip()
    if not clean:
        return None, None, None

    if defn.field_type == "text":
        if len(clean) > 1000:
            raise ValueError(f"'{defn.label}' must be 1,000 characters or fewer.")
        return clean, None, None

    if defn.field_type == "choice":
        allowed = get_custom_field_choices(defn)
        if allowed and clean not in allowed:
            raise ValueError(f"'{defn.label}' must be one of: {', '.join(allowed)}.")
        return clean[:1000], None, None

    if defn.field_type == "number":
        try:
            dec = Decimal(clean.replace(",", ""))
        except InvalidOperation as exc:
            raise ValueError(f"'{defn.label}' must be a valid number.") from exc
        return None, dec, None

    if defn.field_type == "date":
        try:
            parsed_date = date.fromisoformat(clean)
        except ValueError as exc:
            raise ValueError(f"'{defn.label}' must be a valid date (YYYY-MM-DD).") from exc
        return None, None, parsed_date

    return clean[:1000], None, None


def format_custom_field_value(defn: CustomFieldDefinition, val: CustomFieldValue | None) -> str:
    """Format a CustomFieldValue for human display or form input."""
    if val is None:
        return ""
    if defn.field_type in ("text", "choice"):
        return val.value_text or ""
    if defn.field_type == "number" and val.value_number is not None:
        norm = val.value_number.normalize()
        text = f"{norm:f}"
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text
    if defn.field_type == "date" and val.value_date is not None:
        return val.value_date.isoformat()
    return ""


def record_recent_object_event(
    db: Session,
    *,
    user: User,
    object_id: int,
    action: str,
) -> None:
    """Record or refresh a recent viewed/edited entry for the current user."""
    existing = db.execute(
        select(RecentObjectView).where(
            RecentObjectView.user_id == user.id,
            RecentObjectView.object_id == object_id,
            RecentObjectView.action == action,
        )
    ).scalar_one_or_none()
    now = utcnow()
    if existing is not None:
        existing.occurred_at = now
    else:
        db.add(
            RecentObjectView(
                user_id=user.id,
                object_id=object_id,
                action=action,
                occurred_at=now,
            )
        )


def _clean_opt(val: Any, max_len: int | None = None) -> str | None:
    text = str(val if val is not None else "").strip()
    if not text:
        return None
    if max_len is not None and len(text) > max_len:
        raise ValueError(f"Value exceeds maximum length of {max_len} characters.")
    return text


def _parse_optional_iso_date(raw: Any, field_label: str = "Date") -> date | None:
    if raw is None:
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    clean = str(raw).strip()
    if not clean:
        return None
    try:
        return date.fromisoformat(clean)
    except ValueError as exc:
        raise ValueError(f"{field_label} must be a valid YYYY-MM-DD date.") from exc


def _validate_core_payload(data: dict[str, Any]) -> dict[str, Any]:
    accession = _clean_opt(data.get("accession_number"), 100)
    if not accession:
        raise ValueError("Accession number is required.")

    accession_date = _parse_optional_iso_date(data.get("accession_date"), "Accession date")

    title = _clean_opt(data.get("title"), 255)
    if not title:
        raise ValueError("Title is required.")

    date_display = _clean_opt(data.get("date_display"), 120)
    date_start, date_end = parse_date_years(
        date_display,
        data.get("date_start"),
        data.get("date_end"),
    )

    loc_raw = data.get("current_location_id")
    loc_id: int | None = None
    if loc_raw not in (None, "", "0"):
        try:
            loc_id = int(str(loc_raw))
        except ValueError as exc:
            raise ValueError("Invalid location selection.") from exc

    status_val = _clean_opt(data.get("status"), 60) or "In storage"

    return {
        "accession_number": accession,
        "accession_date": accession_date,
        "title": title,
        "object_type": _clean_opt(data.get("object_type"), 120),
        "description": _clean_opt(data.get("description")),
        "maker": _clean_opt(data.get("maker"), 255),
        "date_display": date_display,
        "date_start": date_start,
        "date_end": date_end,
        "medium": _clean_opt(data.get("medium"), 500),
        "dimensions": _clean_opt(data.get("dimensions"), 255),
        "condition": _clean_opt(data.get("condition"), 120),
        "condition_notes": _clean_opt(data.get("condition_notes")),
        "provenance": _clean_opt(data.get("provenance")),
        "credit_line": _clean_opt(data.get("credit_line"), 255),
        "keywords": _clean_opt(data.get("keywords"), 500),
        "notes": _clean_opt(data.get("notes")),
        "status": status_val,
        "current_location_id": loc_id,
    }


def _enforce_deaccession_transition(
    *,
    old_status: str | None,
    new_status: str,
    user: User,
) -> str:
    """Enforce admin/typed-confirmation rules for entering or leaving Deaccessioned status."""
    clean = (new_status or "").strip()
    is_new_deacc = clean.lower() == "deaccessioned"
    was_deacc = (old_status or "").strip().lower() == "deaccessioned"
    if is_new_deacc and not was_deacc:
        raise ValueError(
            "Deaccessioning requires administrator confirmation via the Deaccession dialog."
        )
    if was_deacc and not is_new_deacc and user.role != "admin":
        raise ValueError(
            "Only administrators can restore a deaccessioned object to active status."
        )
    return "Deaccessioned" if is_new_deacc else clean


def create_object(
    db: Session,
    *,
    data: dict[str, Any],
    custom_inputs: dict[int, str] | None = None,
    user: User,
) -> CollectionObject:
    """Validate and insert a new CollectionObject with custom fields, location history, and audit log."""
    cleaned = _validate_core_payload(data)
    cleaned["status"] = _enforce_deaccession_transition(
        old_status=None, new_status=cleaned["status"], user=user
    )
    from app.services.vocabulary_service import validate_strict_vocabularies_for_object

    cleaned, custom_inputs = validate_strict_vocabularies_for_object(
        db, core_data=cleaned, custom_inputs=custom_inputs
    )

    dup = db.execute(
        select(CollectionObject.id).where(
            func.lower(CollectionObject.accession_number) == cleaned["accession_number"].lower()
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise ValueError(f"Accession number '{cleaned['accession_number']}' is already in use.")

    loc: Location | None = None
    if cleaned["current_location_id"] is not None:
        loc = db.get(Location, cleaned["current_location_id"])
        if loc is None or not loc.is_active:
            raise ValueError("Selected location does not exist.")

    now = utcnow()
    obj = CollectionObject(
        **cleaned,
        version=1,
        created_at=now,
        created_by=user.id,
        updated_at=now,
        updated_by=user.id,
    )
    db.add(obj)
    db.flush()

    if loc is not None:
        db.add(
            LocationHistory(
                object_id=obj.id,
                from_location_id=None,
                to_location_id=loc.id,
                from_location_text=None,
                to_location_text=loc.full_path,
                moved_by=user.id,
                moved_at=now,
                reason="Initial catalog entry",
            )
        )

    if custom_inputs:
        defs_by_id = {d.id: d for d in list_custom_field_definitions(db)}
        for field_id, raw_val in custom_inputs.items():
            defn = defs_by_id.get(field_id)
            if defn is None:
                continue
            v_text, v_num, v_date = parse_custom_field_input(defn, raw_val)
            if v_text is not None or v_num is not None or v_date is not None:
                db.add(
                    CustomFieldValue(
                        object_id=obj.id,
                        field_id=defn.id,
                        value_text=v_text,
                        value_number=v_num,
                        value_date=v_date,
                    )
                )

    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="create",
        summary=f"Created object {obj.accession_number} — '{obj.title}'",
    )
    record_recent_object_event(db, user=user, object_id=obj.id, action="edited")
    db.commit()
    db.refresh(obj)
    return obj


def update_object(
    db: Session,
    *,
    object_id: int,
    expected_version: int,
    data: dict[str, Any],
    custom_inputs: dict[int, str] | None = None,
    user: User,
) -> CollectionObject:
    """Update an object with optimistic locking, location-change tracking, and field-level audit diff."""
    stmt = (
        select(CollectionObject)
        .options(
            selectinload(CollectionObject.current_location),
            selectinload(CollectionObject.custom_values),
        )
        .where(CollectionObject.id == object_id)
    )
    obj = db.execute(stmt).scalar_one_or_none()
    if obj is None:
        raise LookupError("Object not found.")

    if obj.version != expected_version:
        editor_name = "another user"
        if obj.updated_by:
            editor = db.get(User, obj.updated_by)
            if editor is not None:
                editor_name = editor.display_name
        raise OptimisticLockError(
            current_object=obj,
            updated_by_name=editor_name,
            updated_at=obj.updated_at,
        )

    cleaned = _validate_core_payload(data)
    cleaned["status"] = _enforce_deaccession_transition(
        old_status=obj.status, new_status=cleaned["status"], user=user
    )
    from app.services.vocabulary_service import (
        CONTROLLED_FIELD_MAP,
        validate_strict_vocabularies_for_object,
    )

    changed_core = {
        k for k in CONTROLLED_FIELD_MAP if getattr(obj, k, None) != cleaned.get(k)
    }
    changed_cf: set[int] = set()
    if custom_inputs is not None:
        existing_by_fid = {cv.field_id: (cv.value_text or "").strip() for cv in obj.custom_values}
        for fid, raw_val in custom_inputs.items():
            if existing_by_fid.get(fid, "") != str(raw_val or "").strip():
                changed_cf.add(fid)
    cleaned, custom_inputs = validate_strict_vocabularies_for_object(
        db,
        core_data=cleaned,
        custom_inputs=custom_inputs,
        changed_core_fields=changed_core,
        changed_custom_ids=changed_cf,
    )

    dup = db.execute(
        select(CollectionObject.id).where(
            func.lower(CollectionObject.accession_number) == cleaned["accession_number"].lower(),
            CollectionObject.id != obj.id,
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise ValueError(f"Accession number '{cleaned['accession_number']}' is already in use.")

    new_loc: Location | None = None
    if cleaned["current_location_id"] is not None:
        new_loc = db.get(Location, cleaned["current_location_id"])
        if new_loc is None or not new_loc.is_active:
            raise ValueError("Selected location does not exist.")

    # Atomic SQL compare-and-swap on (id, version) so concurrent writers can never silently overwrite
    claim = db.execute(
        update(CollectionObject)
        .where(
            CollectionObject.id == obj.id,
            CollectionObject.version == expected_version,
        )
        .values(version=expected_version + 1)
    )
    if claim.rowcount != 1:
        db.rollback()
        fresh = db.execute(stmt).scalar_one()
        editor_name = "another user"
        if fresh.updated_by:
            editor = db.get(User, fresh.updated_by)
            if editor is not None:
                editor_name = editor.display_name
        raise OptimisticLockError(
            current_object=fresh,
            updated_by_name=editor_name,
            updated_at=fresh.updated_at,
        )

    old_loc = obj.current_location
    old_loc_id = obj.current_location_id

    changes: dict[str, dict[str, Any]] = {}
    tracked_fields = [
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
    ]
    for field_name in tracked_fields:
        old_val = getattr(obj, field_name)
        new_val = cleaned[field_name]
        if old_val != new_val:
            changes[field_name] = {"old": old_val, "new": new_val}
            setattr(obj, field_name, new_val)

    now = utcnow()
    if old_loc_id != cleaned["current_location_id"]:
        old_loc_text = old_loc.full_path if old_loc else None
        new_loc_text = new_loc.full_path if new_loc else "Unassigned"
        changes["current_location"] = {"old": old_loc_text, "new": new_loc.full_path if new_loc else None}
        obj.current_location_id = cleaned["current_location_id"]
        if new_loc is not None:
            db.add(
                LocationHistory(
                    object_id=obj.id,
                    from_location_id=old_loc_id,
                    to_location_id=new_loc.id,
                    from_location_text=old_loc_text,
                    to_location_text=new_loc_text,
                    moved_by=user.id,
                    moved_at=now,
                    reason="Updated on object record",
                )
            )

    if custom_inputs is not None:
        defs_by_id = {d.id: d for d in list_custom_field_definitions(db)}
        existing_by_fid = {cv.field_id: cv for cv in obj.custom_values}
        for field_id, defn in defs_by_id.items():
            if field_id not in custom_inputs:
                continue
            raw_val = custom_inputs[field_id]
            v_text, v_num, v_date = parse_custom_field_input(defn, raw_val)
            existing_cv = existing_by_fid.get(field_id)
            old_formatted = format_custom_field_value(defn, existing_cv)

            if v_text is None and v_num is None and v_date is None:
                if existing_cv is not None:
                    db.delete(existing_cv)
                    changes[f"custom:{defn.label}"] = {"old": old_formatted, "new": None}
            else:
                if existing_cv is None:
                    existing_cv = CustomFieldValue(
                        object_id=obj.id,
                        field_id=field_id,
                        value_text=v_text,
                        value_number=v_num,
                        value_date=v_date,
                    )
                    db.add(existing_cv)
                else:
                    existing_cv.value_text = v_text
                    existing_cv.value_number = v_num
                    existing_cv.value_date = v_date
                new_formatted = format_custom_field_value(defn, existing_cv)
                if old_formatted != new_formatted:
                    changes[f"custom:{defn.label}"] = {"old": old_formatted or None, "new": new_formatted}

    obj.version = expected_version + 1
    obj.updated_at = now
    obj.updated_by = user.id

    changed_keys = ", ".join(changes.keys()) if changes else "no field changes"
    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="update",
        summary=f"Updated {obj.accession_number} ({changed_keys})",
        changes=changes or None,
    )
    record_recent_object_event(db, user=user, object_id=obj.id, action="edited")
    db.commit()
    db.refresh(obj)
    return obj


def update_object_status_inline(
    db: Session,
    *,
    object_id: int,
    new_status: str,
    user: User,
) -> CollectionObject:
    """Update an object's status inline from the Overview page with audit logging."""
    obj = db.get(CollectionObject, object_id)
    if obj is None:
        raise LookupError("Object not found.")
    clean_status = _clean_opt(new_status, 60)
    if not clean_status:
        raise ValueError("Status cannot be empty.")
    clean_status = _enforce_deaccession_transition(
        old_status=obj.status, new_status=clean_status, user=user
    )
    old_status = obj.status
    if old_status != clean_status:
        now = utcnow()
        obj.status = clean_status
        obj.version += 1
        obj.updated_at = now
        obj.updated_by = user.id
        log_audit_event(
            db,
            user=user,
            entity_type="object",
            entity_id=obj.id,
            action="update",
            summary=f"Changed status of {obj.accession_number} from '{old_status}' to '{clean_status}'",
            changes={"status": {"old": old_status, "new": clean_status}},
        )
        record_recent_object_event(db, user=user, object_id=obj.id, action="edited")
        db.commit()
        db.refresh(obj)
    return obj


def deaccession_object(
    db: Session,
    *,
    object_id: int,
    confirmation_text: str,
    reason: str | None,
    user: User,
) -> CollectionObject:
    """Mark an object as Deaccessioned after verifying exact typed confirmation."""
    if user.role != "admin":
        raise ValueError("Only administrators can deaccession objects.")
    obj = db.get(CollectionObject, object_id)
    if obj is None:
        raise LookupError("Object not found.")
    if (confirmation_text or "").strip() != "DEACCESSION":
        raise ValueError("Please type DEACCESSION exactly to confirm deaccessioning this object.")
    old_status = obj.status
    now = utcnow()
    obj.status = "Deaccessioned"
    if reason and reason.strip():
        note_line = f"[Deaccessioned {now.strftime('%Y-%m-%d')}] {reason.strip()}"
        obj.notes = f"{obj.notes}\n{note_line}".strip() if obj.notes else note_line
    obj.version += 1
    obj.updated_at = now
    obj.updated_by = user.id
    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="deaccession",
        summary=f"Deaccessioned {obj.accession_number} ('{obj.title}')",
        changes={"status": {"old": old_status, "new": "Deaccessioned"}},
    )
    db.commit()
    db.refresh(obj)
    return obj


def list_deaccessioned_objects(db: Session) -> list[CollectionObject]:
    """Return all deaccessioned objects ordered by most recently updated."""
    stmt = (
        select(CollectionObject)
        .where(CollectionObject.status == "Deaccessioned")
        .order_by(CollectionObject.updated_at.desc(), CollectionObject.accession_number.asc())
    )
    return list(db.execute(stmt).scalars().all())


def delete_object(
    db: Session,
    config: AppConfig,
    *,
    object_id: int,
    user: User,
) -> None:
    """Delete an object, clean up its media files on disk, and record an audit log entry."""
    stmt = (
        select(CollectionObject)
        .options(
            selectinload(CollectionObject.images),
            selectinload(CollectionObject.documents),
        )
        .where(CollectionObject.id == object_id)
    )
    obj = db.execute(stmt).scalar_one_or_none()
    if obj is None:
        raise LookupError("Object not found.")

    open_loans = list(
        db.execute(
            select(Loan.loan_number)
            .join(LoanObject, LoanObject.loan_id == Loan.id)
            .where(LoanObject.object_id == object_id, Loan.status != "returned")
            .order_by(Loan.loan_number.asc())
        )
        .scalars()
        .all()
    )
    if open_loans:
        joined = ", ".join(open_loans)
        raise ValueError(
            f"Cannot delete {obj.accession_number} while it is attached to open loan(s) ({joined}). "
            "Mark the loan Returned or remove the object from the loan first."
        )

    disk_paths = []
    for im in obj.images:
        disk_paths.append(config.media_dir / im.file_path)
        disk_paths.append(config.media_dir / im.thumb_path)
        disk_paths.append(config.media_dir / f"previews/{Path(im.file_path).stem}_preview.jpg")
    for doc in obj.documents:
        disk_paths.append(config.media_dir / doc.file_path)

    acc = obj.accession_number
    title = obj.title
    db.delete(obj)
    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=object_id,
        action="delete",
        summary=f"Deleted object {acc} — '{title}'",
    )
    db.commit()

    for path in disk_paths:
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            pass


def query_objects(
    db: Session,
    *,
    q: str = "",
    scope: str = "all",
    view: str = "all",
    sort: str = "accession_number",
    direction: str = "asc",
    f_accession: str = "",
    f_title: str = "",
    f_maker: str = "",
    f_date_min: int | None = None,
    f_date_max: int | None = None,
    f_medium: str = "",
    f_location_id: int | None = None,
    f_status: str = "",
    f_cf: dict[int, str] | None = None,
    enabled_modules: dict[str, bool] | None = None,
    table_custom_defs: list[CustomFieldDefinition] | None = None,
    page: int = 1,
    per_page: int = 100,
) -> ObjectSearchResult:
    """Execute live search, saved-view filtering, column-header filtering, and sorting."""
    modules = enabled_modules or {}
    table_defs = table_custom_defs if table_custom_defs is not None else list_custom_field_definitions(db, table_only=True)
    all_defs = list_custom_field_definitions(db)
    defs_by_id = {d.id: d for d in all_defs}

    # Sidebar counts (active collection excludes Deaccessioned objects)
    status_rows = db.execute(
        select(CollectionObject.status, func.count(CollectionObject.id))
        .where(CollectionObject.status != "Deaccessioned")
        .group_by(CollectionObject.status)
    ).all()
    status_map = {st: int(cnt) for st, cnt in status_rows}
    total_collection_count = sum(status_map.values())
    needs_conservation_count = int(
        db.execute(
            select(func.count(CollectionObject.id)).where(
                CollectionObject.status != "Deaccessioned",
                or_(
                    CollectionObject.needs_conservation.is_(True),
                    CollectionObject.condition == "Needs conservation",
                ),
            )
        ).scalar_one()
    )
    view_counts = {
        "all": total_collection_count,
        "on_view": status_map.get("On view", 0),
        "in_storage": status_map.get("In storage", 0),
        "needs_conservation": needs_conservation_count,
    }

    list_rows = db.execute(
        select(ObjectList, func.count(ListItem.id))
        .outerjoin(ListItem, ListItem.list_id == ObjectList.id)
        .group_by(ObjectList.id)
        .order_by(ObjectList.name.asc())
    ).all()
    user_lists = [(lst, int(cnt)) for lst, cnt in list_rows]

    stmt = (
        select(CollectionObject)
        .outerjoin(Location, Location.id == CollectionObject.current_location_id)
    )

    list_membership_filtered = False
    # Saved view filter
    if view == "on_view":
        stmt = stmt.where(CollectionObject.status == "On view")
    elif view == "in_storage":
        stmt = stmt.where(CollectionObject.status == "In storage")
    elif view == "needs_conservation":
        stmt = stmt.where(
            or_(
                CollectionObject.needs_conservation.is_(True),
                CollectionObject.condition == "Needs conservation",
            )
        )
    elif view.startswith("list:"):
        try:
            list_id = int(view.split(":", 1)[1])
            lst_obj = db.get(ObjectList, list_id)
            if lst_obj is not None and lst_obj.list_type == "saved_view" and lst_obj.filter_json:
                try:
                    saved = json.loads(lst_obj.filter_json)
                    if not q and saved.get("q"):
                        q = str(saved["q"])
                        scope = str(saved.get("scope") or scope)
                    if not f_status and saved.get("f_status"):
                        f_status = str(saved["f_status"])
                    if not f_medium and saved.get("f_medium"):
                        f_medium = str(saved["f_medium"])
                    if not f_maker and saved.get("f_maker"):
                        f_maker = str(saved["f_maker"])
                    if f_location_id is None and saved.get("f_location_id"):
                        f_location_id = int(saved["f_location_id"])
                except (ValueError, TypeError):
                    pass
            else:
                stmt = stmt.where(
                    CollectionObject.id.in_(
                        select(ListItem.object_id).where(ListItem.list_id == list_id)
                    )
                )
                list_membership_filtered = True
        except ValueError:
            pass

    # Search bar query + scope (Boolean, natural-language, and controlled-vocabulary-aware)
    # Evaluated AFTER saved_view loading so saved views' stored `q`/`scope` filters apply.
    q_clean = (q or "").strip()
    parsed_search = (
        build_object_search(
            db,
            q=q_clean,
            scope=scope,
            enabled_modules=modules,
            module_registry=MODULE_REGISTRY,
        )
        if q_clean
        else None
    )
    if not (parsed_search and parsed_search.includes_deaccessioned and view == "all" and not f_status):
        stmt = stmt.where(CollectionObject.status != "Deaccessioned")
    if parsed_search is not None and parsed_search.clause is not None:
        stmt = stmt.where(parsed_search.clause)

    # Column-header filters
    if f_accession.strip():
        pat = f"%{escape_like(f_accession.strip().lower())}%"
        stmt = stmt.where(func.lower(CollectionObject.accession_number).like(pat, escape="\\"))
    if f_title.strip():
        pat = f"%{escape_like(f_title.strip().lower())}%"
        stmt = stmt.where(func.lower(CollectionObject.title).like(pat, escape="\\"))
    if f_maker.strip():
        pat = f"%{escape_like(f_maker.strip().lower())}%"
        stmt = stmt.where(func.lower(CollectionObject.maker).like(pat, escape="\\"))
    if f_medium.strip():
        pat = f"%{escape_like(f_medium.strip().lower())}%"
        stmt = stmt.where(func.lower(CollectionObject.medium).like(pat, escape="\\"))
    if f_date_min is not None:
        stmt = stmt.where(CollectionObject.date_end >= f_date_min)
    if f_date_max is not None:
        stmt = stmt.where(CollectionObject.date_start <= f_date_max)
    if f_location_id is not None:
        stmt = stmt.where(CollectionObject.current_location_id == f_location_id)
    if f_status.strip():
        stmt = stmt.where(CollectionObject.status == f_status.strip())

    has_any_cf_filter = False
    if f_cf:
        for cf_id, cf_query in f_cf.items():
            cf_clean = (cf_query or "").strip()
            if not cf_clean or cf_id not in defs_by_id:
                continue
            has_any_cf_filter = True
            cf_pat = f"%{escape_like(cf_clean.lower())}%"
            stmt = stmt.where(
                CollectionObject.id.in_(
                    select(CustomFieldValue.object_id).where(
                        CustomFieldValue.field_id == cf_id,
                        or_(
                            func.lower(CustomFieldValue.value_text).like(cf_pat, escape="\\"),
                            cast(CustomFieldValue.value_number, String).like(cf_pat, escape="\\"),
                            cast(CustomFieldValue.value_date, String).like(cf_pat, escape="\\"),
                        ),
                    )
                )
            )

    has_any_col_filter = bool(
        f_accession.strip()
        or f_title.strip()
        or f_maker.strip()
        or f_medium.strip()
        or f_date_min is not None
        or f_date_max is not None
        or f_location_id is not None
        or f_status.strip()
        or has_any_cf_filter
    )

    if not q_clean and not has_any_col_filter and not list_membership_filtered and view in view_counts:
        filtered_count = int(view_counts[view])
    else:
        count_stmt = stmt.with_only_columns(func.count(CollectionObject.id)).order_by(None)
        filtered_count = int(db.execute(count_stmt).scalar_one())

    # Column sorting
    order_fn = desc if direction == "desc" else asc
    if sort == "title":
        stmt = stmt.order_by(order_fn(func.lower(CollectionObject.title)), CollectionObject.accession_number.asc())
    elif sort == "maker":
        stmt = stmt.order_by(
            CollectionObject.maker.is_(None).asc(),
            order_fn(func.lower(CollectionObject.maker)),
            CollectionObject.accession_number.asc(),
        )
    elif sort == "date":
        stmt = stmt.order_by(
            CollectionObject.date_start.is_(None).asc(),
            order_fn(CollectionObject.date_start),
            CollectionObject.accession_number.asc(),
        )
    elif sort == "medium":
        stmt = stmt.order_by(
            CollectionObject.medium.is_(None).asc(),
            order_fn(func.lower(CollectionObject.medium)),
            CollectionObject.accession_number.asc(),
        )
    elif sort == "location":
        stmt = stmt.order_by(
            Location.full_path.is_(None).asc(),
            order_fn(func.lower(Location.full_path)),
            CollectionObject.accession_number.asc(),
        )
    elif sort == "accession_date":
        stmt = stmt.order_by(
            CollectionObject.accession_date.is_(None).asc(),
            order_fn(CollectionObject.accession_date),
            CollectionObject.accession_number.asc(),
        )
    elif sort == "condition":
        stmt = stmt.order_by(
            CollectionObject.condition.is_(None).asc(),
            order_fn(func.lower(CollectionObject.condition)),
            CollectionObject.accession_number.asc(),
        )
    elif sort == "object_type":
        stmt = stmt.order_by(
            CollectionObject.object_type.is_(None).asc(),
            order_fn(func.lower(CollectionObject.object_type)),
            CollectionObject.accession_number.asc(),
        )
    elif sort == "status":
        stmt = stmt.order_by(order_fn(CollectionObject.status), CollectionObject.accession_number.asc())
    elif sort.startswith("cf:"):
        try:
            cf_id = int(sort.split(":", 1)[1])
            defn = defs_by_id.get(cf_id)
        except ValueError:
            defn = None
        if defn is not None:
            cf_alias = CustomFieldValue
            stmt = stmt.outerjoin(
                cf_alias,
                (cf_alias.object_id == CollectionObject.id) & (cf_alias.field_id == defn.id),
            )
            if defn.field_type == "number":
                sort_col = cf_alias.value_number
            elif defn.field_type == "date":
                sort_col = cf_alias.value_date
            else:
                sort_col = func.lower(cf_alias.value_text)
            stmt = stmt.order_by(sort_col.is_(None).asc(), order_fn(sort_col), CollectionObject.accession_number.asc())
        else:
            stmt = stmt.order_by(order_fn(CollectionObject.accession_number))
    else:
        stmt = stmt.order_by(order_fn(CollectionObject.accession_number))

    per_page = max(1, min(per_page, 500))
    total_pages = max(1, (filtered_count + per_page - 1) // per_page)
    page = max(1, min(page, total_pages))
    offset = (page - 1) * per_page

    page_stmt = (
        stmt.options(selectinload(CollectionObject.current_location))
        .offset(offset)
        .limit(per_page)
    )
    objects = list(db.execute(page_stmt).scalars().all())
    obj_ids = [o.id for o in objects]

    primary_thumbs: dict[int, str] = {}
    custom_table_values: dict[tuple[int, int], str] = {}
    match_hints: dict[int, str] = {}

    if obj_ids:
        img_rows = db.execute(
            select(ObjectImage)
            .where(ObjectImage.object_id.in_(obj_ids))
            .order_by(ObjectImage.is_primary.desc(), ObjectImage.sort_order.asc(), ObjectImage.id.asc())
        ).scalars().all()
        for im in img_rows:
            if im.object_id not in primary_thumbs:
                primary_thumbs[im.object_id] = im.thumb_path

        if table_defs or q_clean:
            cf_rows = db.execute(
                select(CustomFieldValue).where(CustomFieldValue.object_id.in_(obj_ids))
            ).scalars().all()
            cf_by_obj: dict[int, list[CustomFieldValue]] = {}
            for cv in cf_rows:
                cf_by_obj.setdefault(cv.object_id, []).append(cv)
                defn = defs_by_id.get(cv.field_id)
                if defn is not None:
                    custom_table_values[(cv.object_id, cv.field_id)] = format_custom_field_value(defn, cv)
        else:
            cf_by_obj = {}

        if q_clean:
            needle = q_clean.lower()
            exh_by_obj: dict[int, list[str]] = {}
            loan_by_obj: dict[int, list[str]] = {}
            if modules.get("exhibitions"):
                for oid, ename in db.execute(
                    select(ExhibitionObject.object_id, Exhibition.name)
                    .join(Exhibition, Exhibition.id == ExhibitionObject.exhibition_id)
                    .where(ExhibitionObject.object_id.in_(obj_ids))
                ).all():
                    exh_by_obj.setdefault(oid, []).append(ename)
            if modules.get("loans"):
                for oid, lnum, cname in db.execute(
                    select(LoanObject.object_id, Loan.loan_number, Loan.counterparty_name)
                    .join(Loan, Loan.id == LoanObject.loan_id)
                    .where(LoanObject.object_id.in_(obj_ids))
                ).all():
                    loan_by_obj.setdefault(oid, []).append(f"{lnum} {cname}")

            for obj in objects:
                matched_labels: list[str] = []
                checks = [
                    ("accession #", obj.accession_number),
                    ("accession date", obj.accession_date.isoformat() if obj.accession_date else None),
                    ("title", obj.title),
                    ("object type", obj.object_type),
                    ("maker", obj.maker),
                    ("date", obj.date_display),
                    ("materials", obj.medium),
                    ("description", obj.description),
                    ("keywords", obj.keywords),
                    ("provenance", obj.provenance),
                    ("condition", f"{obj.condition or ''} {obj.condition_notes or ''}"),
                    ("credit line", obj.credit_line),
                    ("notes", obj.notes),
                    ("location", obj.current_location.full_path if obj.current_location else None),
                    ("status", obj.status),
                ]
                for label_name, val in checks:
                    if val and needle in val.lower():
                        matched_labels.append(label_name)

                for cv in cf_by_obj.get(obj.id, []):
                    defn = defs_by_id.get(cv.field_id)
                    if defn is not None:
                        formatted = format_custom_field_value(defn, cv)
                        if formatted and needle in formatted.lower():
                            matched_labels.append(defn.label)

                if any(needle in en.lower() for en in exh_by_obj.get(obj.id, [])):
                    matched_labels.append("exhibitions")
                if any(needle in ln.lower() for ln in loan_by_obj.get(obj.id, [])):
                    matched_labels.append("loans")

                if matched_labels:
                    match_hints[obj.id] = "Matched in " + ", ".join(matched_labels[:3])

    return ObjectSearchResult(
        objects=objects,
        primary_thumbs=primary_thumbs,
        custom_table_values=custom_table_values,
        match_hints=match_hints,
        total_collection_count=total_collection_count,
        filtered_count=filtered_count,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        view_counts=view_counts,
        user_lists=user_lists,
        parsed_chips=parsed_search.chips if parsed_search is not None else [],
    )


def get_adjacent_object_ids(db: Session, obj: CollectionObject) -> tuple[int | None, int | None]:
    """Return (previous_id, next_id) ordered alphabetically by accession_number."""
    prev_id = db.execute(
        select(CollectionObject.id)
        .where(CollectionObject.accession_number < obj.accession_number)
        .order_by(CollectionObject.accession_number.desc())
        .limit(1)
    ).scalar_one_or_none()
    next_id = db.execute(
        select(CollectionObject.id)
        .where(CollectionObject.accession_number > obj.accession_number)
        .order_by(CollectionObject.accession_number.asc())
        .limit(1)
    ).scalar_one_or_none()
    return prev_id, next_id


def get_object_memberships(
    db: Session,
    object_id: int,
    enabled_modules: dict[str, bool],
) -> dict[str, list[dict[str, Any]]]:
    """Return list and enabled-module memberships via MODULE_REGISTRY."""
    result: dict[str, list[dict[str, Any]]] = {
        "lists": [
            {"id": lst.id, "name": lst.name, "chip_label": lst.name, "href": f"/?view=list:{lst.id}"}
            for lst in db.execute(
                select(ObjectList)
                .join(ListItem, ListItem.list_id == ObjectList.id)
                .where(ListItem.object_id == object_id)
                .order_by(ObjectList.name.asc())
            ).scalars().all()
        ],
        "exhibitions": [],
        "loans": [],
    }
    for mod_key, mod in MODULE_REGISTRY.modules.items():
        if enabled_modules.get(mod_key):
            result[mod_key] = mod.get_object_memberships(db, object_id)
        else:
            result[mod_key] = []
    return result


def resolve_start_with_object_ids(
    db: Session,
    *,
    start_with: str = "empty",
    selected_ids_raw: str = "",
    search_q: str = "",
    search_scope: str = "all",
    enabled_modules: dict[str, bool] | None = None,
) -> list[int]:
    """Resolve initial object IDs for 'Start with: empty | selected | search' dialogs."""
    mode = (start_with or "empty").strip().lower()
    if mode == "selected" and selected_ids_raw.strip():
        ids: list[int] = []
        for token in selected_ids_raw.split(","):
            token = token.strip()
            if token.isdigit():
                ids.append(int(token))
        if not ids:
            return []
        valid = db.execute(select(CollectionObject.id).where(CollectionObject.id.in_(ids))).scalars().all()
        valid_set = set(valid)
        return [oid for oid in ids if oid in valid_set]

    if mode == "search" and search_q.strip():
        res = query_objects(
            db,
            q=search_q.strip(),
            scope=search_scope or "all",
            enabled_modules=enabled_modules,
            page=1,
            per_page=500,
        )
        return [o.id for o in res.objects]

    return []


def search_objects_for_picker(db: Session, q: str = "", limit: int = 40) -> list[CollectionObject]:
    """Return objects matching accession number or title for '+ Add objects' pickers."""
    stmt = select(CollectionObject)
    clean = (q or "").strip()
    if clean:
        pat = f"%{escape_like(clean.lower())}%"
        stmt = stmt.where(
            or_(
                func.lower(CollectionObject.accession_number).like(pat, escape="\\"),
                func.lower(CollectionObject.title).like(pat, escape="\\"),
                func.lower(CollectionObject.maker).like(pat, escape="\\"),
            )
        )
    stmt = stmt.order_by(CollectionObject.accession_number.asc()).limit(limit)
    return list(db.execute(stmt).scalars().all())


def update_general_list(
    db: Session,
    *,
    list_id: int,
    name: str,
    description: str | None,
    user: User,
) -> ObjectList:
    """Rename or update notes on a user-created list."""
    lst = db.get(ObjectList, list_id)
    if lst is None:
        raise LookupError("List not found.")
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("List name is required.")
    old_name = lst.name
    lst.name = clean_name[:160]
    lst.description = (description or "").strip() or None
    lst.updated_at = utcnow()
    log_audit_event(
        db,
        user=user,
        entity_type="list",
        entity_id=lst.id,
        action="update",
        summary=f"Updated list '{lst.name}'",
        changes={"name": {"old": old_name, "new": lst.name}} if old_name != lst.name else None,
    )
    db.commit()
    db.refresh(lst)
    return lst


def delete_general_list(db: Session, *, list_id: int, user: User) -> None:
    """Delete a user-created list without deleting its underlying objects."""
    lst = db.get(ObjectList, list_id)
    if lst is None:
        raise LookupError("List not found.")
    name = lst.name
    db.delete(lst)
    log_audit_event(
        db,
        user=user,
        entity_type="list",
        entity_id=list_id,
        action="delete",
        summary=f"Deleted list '{name}'",
    )
    db.commit()


def remove_object_from_general_list(
    db: Session,
    *,
    list_id: int,
    object_id: int,
    user: User,
) -> None:
    """Remove a single object membership from a general list."""
    item = db.execute(
        select(ListItem).where(ListItem.list_id == list_id, ListItem.object_id == object_id)
    ).scalar_one_or_none()
    if item is None:
        return
    lst = db.get(ObjectList, list_id)
    db.delete(item)
    log_audit_event(
        db,
        user=user,
        entity_type="list",
        entity_id=list_id,
        action="update",
        summary=f"Removed object #{object_id} from list '{lst.name if lst else list_id}'",
    )
    db.commit()


def add_objects_to_general_list(
    db: Session,
    *,
    object_ids: list[int],
    list_id: int | None = None,
    new_list_name: str | None = None,
    user: User,
) -> tuple[ObjectList, int]:
    """Add one or more objects to an existing or newly created general list."""
    clean_ids = sorted({int(oid) for oid in object_ids if oid})
    if not clean_ids:
        raise ValueError("Select at least one object to add to a list.")

    target_list: ObjectList | None = None
    if new_list_name and new_list_name.strip():
        target_list = ObjectList(
            name=new_list_name.strip()[:160],
            list_type="general",
            created_by=user.id,
        )
        db.add(target_list)
        db.flush()
        log_audit_event(
            db,
            user=user,
            entity_type="list",
            entity_id=target_list.id,
            action="create",
            summary=f"Created list '{target_list.name}'",
        )
    elif list_id is not None:
        target_list = db.get(ObjectList, list_id)

    if target_list is None:
        raise ValueError("Choose an existing list or enter a new list name.")

    existing_oids = set(
        db.execute(
            select(ListItem.object_id).where(ListItem.list_id == target_list.id)
        ).scalars().all()
    )
    max_order = db.execute(
        select(func.max(ListItem.sort_order)).where(ListItem.list_id == target_list.id)
    ).scalar_one()
    next_order = (max_order + 1) if max_order is not None else 0

    added = 0
    for oid in clean_ids:
        if oid in existing_oids:
            continue
        if db.get(CollectionObject, oid) is None:
            continue
        db.add(
            ListItem(
                list_id=target_list.id,
                object_id=oid,
                sort_order=next_order,
            )
        )
        next_order += 1
        added += 1

    target_list.updated_at = utcnow()
    log_audit_event(
        db,
        user=user,
        entity_type="list",
        entity_id=target_list.id,
        action="update",
        summary=f"Added {added} object(s) to list '{target_list.name}'",
    )
    db.commit()
    db.refresh(target_list)
    return target_list, added
