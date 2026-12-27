"""Service layer for Intake and Return / Pick-Up Custody Receipts."""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import CollectionObject, ConditionReport, CustodyReceipt, User
from app.services.audit_service import log_audit_event
from app.services.condition_report_service import get_latest_final_report
from app.services.object_service import COMPLETED_STATUS
from app.services.setup_service import DEFAULT_STUDIO_ACCENT_COLOR, get_studio_profile

ALLOWED_RECEIPT_TYPES = ("dropoff", "return")
ALLOWED_RECEIPT_STATUSES = ("draft", "final")
RECEIPT_TYPE_LABELS: dict[str, str] = {
    "dropoff": "Intake",
    "return": "Return / Pick-up",
}
DEFAULT_RECEIPT_TITLES: dict[str, str] = {
    "dropoff": "Object Intake Receipt",
    "return": "Object Return Receipt",
}
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def _clean_type(raw: str | None) -> str:
    val = (raw or "dropoff").strip().lower()
    if val == "intake":
        return "dropoff"
    return val if val in ALLOWED_RECEIPT_TYPES else "dropoff"


def _clean_status(raw: str | None) -> str:
    val = (raw or "final").strip().lower()
    return val if val in ALLOWED_RECEIPT_STATUSES else "final"


def _clean_color(raw: Any, fallback: str) -> str:
    s = str(raw or "").strip()
    return s if HEX_COLOR_RE.match(s) else fallback


def _parse_iso_date(raw: str | None) -> date | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def suggest_next_receipt_number(
    db: Session,
    obj: CollectionObject,
    receipt_type: str,
) -> str:
    """Suggest the next sequential IN/RET receipt number unique on this object."""
    rtype = _clean_type(receipt_type)
    prefix = "RET" if rtype == "return" else "IN"
    existing = set(
        db.execute(
            select(CustodyReceipt.receipt_number).where(
                CustodyReceipt.object_id == obj.id,
                CustodyReceipt.receipt_type == rtype,
            )
        )
        .scalars()
        .all()
    )
    seq = len(existing) + 1
    while True:
        candidate = f"{prefix}-{obj.accession_number}-{seq}"
        if candidate not in existing:
            return candidate
        seq += 1


def serialize_condition_reports_for_picker(obj: CollectionObject) -> list[dict[str, Any]]:
    """Return sorted JSON-safe descriptors for linking a ConditionReport to a receipt."""
    ordered = sorted(obj.condition_reports, key=lambda r: (r.checked_date, r.id), reverse=True)
    return [
        {
            "id": r.id,
            "report_number": r.report_number or f"CR-{obj.accession_number}-{r.id}",
            "checked_date": r.checked_date.isoformat(),
            "overall_condition": r.overall_condition,
            "status": r.status,
            "summary_notes": r.summary_notes or "",
        }
        for r in ordered
    ]


def build_default_receipt_context(
    db: Session,
    obj: CollectionObject,
    current_user: User,
    receipt_type: str = "dropoff",
) -> dict[str, Any]:
    """Build initial form & snapshot context pre-filled from Studio, Client, Object, and latest CR."""
    rtype = _clean_type(receipt_type)
    studio = get_studio_profile(db)
    client = obj.client
    latest_cr = get_latest_final_report(db, obj.id)

    cond_summary = ""
    if latest_cr is not None:
        if latest_cr.summary_notes:
            cond_summary = f"{latest_cr.overall_condition} — {latest_cr.summary_notes}"
        else:
            cond_summary = latest_cr.overall_condition
    elif obj.condition_notes:
        cond_summary = obj.condition_notes
    elif obj.condition:
        cond_summary = obj.condition

    terms = studio["default_return_terms"] if rtype == "return" else studio["default_dropoff_terms"]

    return {
        "receipt_type": rtype,
        "title": DEFAULT_RECEIPT_TITLES[rtype],
        "receipt_number": suggest_next_receipt_number(db, obj, rtype),
        "status": "final",
        "receipt_date": date.today().isoformat(),
        "receipt_time": "",
        "location_text": studio["studio_address"],
        "condition_report_id": latest_cr.id if latest_cr is not None else None,
        "accompanying_items": "",
        "condition_summary": cond_summary,
        "terms_text": terms,
        "exceptions_notes": "",
        "client_printed_name": ((client.contact_person or client.name) if client else ""),
        "client_title": "",
        "conservator_printed_name": current_user.display_name,
        "conservator_title": "Conservator",
        "snapshot": {
            "lh": [
                studio["institution_name"],
                studio["studio_address"],
                studio["studio_phone"],
                studio["studio_email"],
                studio["studio_website"],
            ],
            "ac": _clean_color(studio["studio_accent_color"], DEFAULT_STUDIO_ACCENT_COLOR),
            "client_name": client.name if client else "",
            "contact_person": (client.contact_person or "") if client else "",
            "email": (client.email or "") if client else "",
            "phone": (client.phone or "") if client else "",
            "accession_number": obj.accession_number,
            "client_reference": obj.client_reference or "",
            "object_title": obj.title or "",
            "maker": obj.maker or "",
            "period": obj.date_display or "",
            "materials": obj.medium or "",
            "dimensions": obj.dimensions or "",
            "report_number": (
                (latest_cr.report_number or f"CR-{obj.accession_number}-{latest_cr.id}")
                if latest_cr is not None
                else ""
            ),
            "report_date": latest_cr.checked_date.isoformat() if latest_cr is not None else "",
        },
    }


def hydrate_receipt_context(
    db: Session,
    obj: CollectionObject,
    receipt: CustodyReceipt,
) -> dict[str, Any]:
    """Return full editable/printable receipt context merging stored JSON snapshot with model fields."""
    studio = get_studio_profile(db)
    client = obj.client
    fallback_snap = {
        "lh": [
            studio["institution_name"],
            studio["studio_address"],
            studio["studio_phone"],
            studio["studio_email"],
            studio["studio_website"],
        ],
        "ac": _clean_color(studio["studio_accent_color"], DEFAULT_STUDIO_ACCENT_COLOR),
        "client_name": client.name if client else "",
        "contact_person": (client.contact_person or "") if client else "",
        "email": (client.email or "") if client else "",
        "phone": (client.phone or "") if client else "",
        "accession_number": obj.accession_number,
        "client_reference": obj.client_reference or "",
        "object_title": obj.title or "",
        "maker": obj.maker or "",
        "period": obj.date_display or "",
        "materials": obj.medium or "",
        "dimensions": obj.dimensions or "",
        "report_number": "",
        "report_date": "",
    }

    stored_snap: dict[str, Any] = {}
    if receipt.receipt_data_json:
        try:
            parsed = json.loads(receipt.receipt_data_json)
            if isinstance(parsed, dict):
                stored_snap = parsed
        except json.JSONDecodeError:
            stored_snap = {}

    merged_snap = {**fallback_snap, **stored_snap}
    raw_lh = merged_snap.get("lh")
    if isinstance(raw_lh, list):
        merged_snap["lh"] = [str(x or "") for x in (raw_lh + ["", "", "", "", ""])[:5]]
    else:
        merged_snap["lh"] = fallback_snap["lh"]
    merged_snap["ac"] = _clean_color(merged_snap.get("ac"), DEFAULT_STUDIO_ACCENT_COLOR)

    return {
        "receipt_type": _clean_type(receipt.receipt_type),
        "title": receipt.title or DEFAULT_RECEIPT_TITLES[_clean_type(receipt.receipt_type)],
        "receipt_number": receipt.receipt_number,
        "status": _clean_status(receipt.status),
        "receipt_date": receipt.receipt_date.isoformat(),
        "receipt_time": receipt.receipt_time or "",
        "location_text": receipt.location_text or "",
        "condition_report_id": receipt.condition_report_id,
        "accompanying_items": receipt.accompanying_items or "",
        "condition_summary": receipt.condition_summary or "",
        "terms_text": receipt.terms_text or "",
        "exceptions_notes": receipt.exceptions_notes or "",
        "client_printed_name": receipt.client_printed_name or "",
        "client_title": receipt.client_title or "",
        "conservator_printed_name": receipt.conservator_printed_name or "",
        "conservator_title": receipt.conservator_title or "",
        "snapshot": merged_snap,
    }


def save_custody_receipt(
    db: Session,
    *,
    obj: CollectionObject,
    receipt: CustodyReceipt | None,
    receipt_type: str,
    receipt_number: str,
    title: str,
    status: str,
    receipt_date_raw: str,
    receipt_time: str,
    location_text: str,
    condition_report_id_raw: str,
    accompanying_items: str,
    condition_summary: str,
    terms_text: str,
    exceptions_notes: str,
    client_printed_name: str,
    client_title: str,
    conservator_printed_name: str,
    conservator_title: str,
    lh_lines: list[str],
    accent_color: str,
    client_name: str,
    contact_person: str,
    client_email: str,
    client_phone: str,
    accession_number: str,
    client_reference: str,
    object_title: str,
    maker: str,
    period: str,
    materials: str,
    dimensions: str,
    report_number: str,
    report_date: str,
    set_intake_date: bool = False,
    mark_completed: bool = False,
    user: User,
) -> CustodyReceipt:
    """Create or update an Intake or Return CustodyReceipt and optionally sync object workflow."""
    rtype = _clean_type(receipt.receipt_type if receipt is not None else receipt_type)
    clean_status = _clean_status(status)

    parsed_date = _parse_iso_date(receipt_date_raw)
    if (receipt_date_raw or "").strip() and parsed_date is None:
        raise ValueError(f"Invalid receipt date '{receipt_date_raw.strip()}'. Use YYYY-MM-DD.")
    if parsed_date is None:
        parsed_date = receipt.receipt_date if receipt is not None else date.today()

    linked_cr: ConditionReport | None = None
    raw_cr = (condition_report_id_raw or "").strip()
    if raw_cr:
        if not raw_cr.isdigit():
            raise ValueError("Invalid condition report selection.")
        linked_cr = db.execute(
            select(ConditionReport).where(
                ConditionReport.id == int(raw_cr),
                ConditionReport.object_id == obj.id,
            )
        ).scalar_one_or_none()
        if linked_cr is None:
            raise ValueError("Selected condition report does not belong to this object.")

    clean_rep_num = (report_number or "").strip()[:80]
    clean_rep_date = (report_date or "").strip()[:40]
    if linked_cr is not None:
        if not clean_rep_num:
            clean_rep_num = linked_cr.report_number or f"CR-{obj.accession_number}-{linked_cr.id}"
        if not clean_rep_date:
            clean_rep_date = linked_cr.checked_date.isoformat()

    clean_lh = [str(x or "").strip()[:400] for x in (lh_lines + ["", "", "", "", ""])[:5]]
    clean_ac = _clean_color(accent_color, DEFAULT_STUDIO_ACCENT_COLOR)
    clean_number = (receipt_number or "").strip()[:80] or (
        receipt.receipt_number
        if receipt is not None and receipt.receipt_number
        else suggest_next_receipt_number(db, obj, rtype)
    )
    clean_title = (title or "").strip()[:255] or DEFAULT_RECEIPT_TITLES[rtype]

    snapshot = {
        "lh": clean_lh,
        "ac": clean_ac,
        "client_name": (client_name or "").strip()[:200],
        "contact_person": (contact_person or "").strip()[:160],
        "email": (client_email or "").strip()[:255],
        "phone": (client_phone or "").strip()[:80],
        "accession_number": (accession_number or "").strip()[:100],
        "client_reference": (client_reference or "").strip()[:100],
        "object_title": (object_title or "").strip()[:255],
        "maker": (maker or "").strip()[:255],
        "period": (period or "").strip()[:120],
        "materials": (materials or "").strip()[:500],
        "dimensions": (dimensions or "").strip()[:255],
        "report_number": clean_rep_num,
        "report_date": clean_rep_date,
    }

    search_parts = [
        clean_number,
        clean_title,
        RECEIPT_TYPE_LABELS[rtype],
        (location_text or "").strip(),
        (accompanying_items or "").strip(),
        (condition_summary or "").strip(),
        (exceptions_notes or "").strip(),
        (client_printed_name or "").strip(),
        (conservator_printed_name or "").strip(),
        snapshot["client_name"],
        snapshot["contact_person"],
        snapshot["accession_number"],
        snapshot["client_reference"],
        snapshot["object_title"],
        snapshot["report_number"],
    ]

    is_new = receipt is None
    if receipt is None:
        receipt = CustodyReceipt(
            object_id=obj.id,
            receipt_type=rtype,
            created_by=user.id,
        )
        db.add(receipt)

    receipt.receipt_type = rtype
    receipt.receipt_number = clean_number
    receipt.title = clean_title
    receipt.status = clean_status
    receipt.receipt_date = parsed_date
    receipt.receipt_time = (receipt_time or "").strip()[:40] or None
    receipt.location_text = (location_text or "").strip()[:255] or None
    receipt.condition_report_id = linked_cr.id if linked_cr is not None else None
    receipt.accompanying_items = (accompanying_items or "").strip() or None
    receipt.condition_summary = (condition_summary or "").strip() or None
    receipt.terms_text = (terms_text or "").strip() or None
    receipt.exceptions_notes = (exceptions_notes or "").strip() or None
    receipt.client_printed_name = (client_printed_name or "").strip()[:160] or None
    receipt.client_title = (client_title or "").strip()[:120] or None
    receipt.conservator_printed_name = (conservator_printed_name or "").strip()[:160] or None
    receipt.conservator_title = (conservator_title or "").strip()[:120] or None
    receipt.receipt_data_json = json.dumps(snapshot, ensure_ascii=False)
    receipt.search_text = "\n".join(p for p in search_parts if p).strip() or None
    db.flush()

    changes: dict[str, Any] = {}
    if clean_status == "final":
        if rtype == "dropoff" and set_intake_date and obj.accession_date is None:
            obj.accession_date = parsed_date
            changes["accession_date"] = {"old": None, "new": parsed_date.isoformat()}
        elif rtype == "return" and mark_completed and obj.status != COMPLETED_STATUS:
            old_status = obj.status
            obj.status = COMPLETED_STATUS
            changes["status"] = {"old": old_status, "new": COMPLETED_STATUS}

    obj.version += 1
    obj.updated_by = user.id

    action_label = "Created" if is_new else "Updated"
    draft_note = "draft " if clean_status == "draft" else ""
    kind_label = "return" if rtype == "return" else "intake"
    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="update",
        summary=f"{action_label} {draft_note}{kind_label} receipt {clean_number} on {obj.accession_number}",
        changes=changes or None,
    )
    return receipt


def delete_custody_receipt(
    db: Session,
    *,
    obj: CollectionObject,
    receipt: CustodyReceipt,
    user: User,
) -> None:
    """Delete a custody receipt while preserving any attached ObjectDocument files."""
    label = receipt.receipt_number or f"#{receipt.id}"
    kind_label = "return" if receipt.receipt_type == "return" else "intake"
    for doc in list(receipt.documents):
        doc.custody_receipt_id = None
    db.delete(receipt)
    db.flush()

    obj.version += 1
    obj.updated_by = user.id
    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="update",
        summary=f"Deleted {kind_label} receipt {label} from {obj.accession_number}",
    )
    db.commit()
