"""Service layer for Treatment Proposal & Authorization and Final Treatment Report builders."""

from __future__ import annotations

import json
import uuid
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import CollectionObject, ConditionReport, TreatmentRecord, User
from app.services.audit_service import log_audit_event
from app.services.condition_report_service import (
    get_latest_final_report,
    sanitize_report_data,
)
from app.services.object_service import COMPLETED_STATUS
from app.services.setup_service import DEFAULT_STUDIO_ACCENT_COLOR, get_studio_profile

ALLOWED_TREATMENT_TYPES = ("proposal", "report")
ALLOWED_TREATMENT_STATUSES = ("draft", "final")
ALLOWED_AUTH_STATUSES = ("pending", "approved", "declined", "n/a")
TREATMENT_TYPE_LABELS: dict[str, str] = {
    "proposal": "Treatment Proposal",
    "report": "Final Treatment Report",
}
DEFAULT_TREATMENT_TITLES: dict[str, str] = {
    "proposal": "Treatment Proposal & Authorization",
    "report": "Final Treatment Report",
}


def _short_uid(prefix: str = "id") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _clean_type(raw: str | None) -> str:
    val = (raw or "proposal").strip().lower()
    return val if val in ALLOWED_TREATMENT_TYPES else "proposal"


def _clean_status(raw: str | None) -> str:
    val = (raw or "final").strip().lower()
    return val if val in ALLOWED_TREATMENT_STATUSES else "final"


def _clean_auth_status(raw: str | None, record_type: str) -> str:
    if record_type == "report":
        return "n/a"
    val = (raw or "pending").strip().lower()
    return val if val in ("pending", "approved", "declined") else "pending"


def _parse_iso_date(raw: str | None) -> date | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def suggest_next_treatment_number(
    db: Session,
    obj: CollectionObject,
    record_type: str,
) -> str:
    """Suggest the next sequential TP/TR number unique on this object."""
    rtype = _clean_type(record_type)
    prefix = "TR" if rtype == "report" else "TP"
    existing = set(
        db.execute(
            select(TreatmentRecord.record_number).where(
                TreatmentRecord.object_id == obj.id,
                TreatmentRecord.record_type == rtype,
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


def _extract_block_values(raw_json: str | None) -> dict[str, str]:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, str] = {}
    for sec in parsed.get("s", []):
        if not isinstance(sec, dict):
            continue
        for blk in sec.get("b", []):
            if not isinstance(blk, dict):
                continue
            key = str(blk.get("k") or "").strip()
            if key and key not in out:
                out[key] = str(blk.get("v") or "")
    return out


def build_default_treatment_payload(
    db: Session,
    obj: CollectionObject,
    current_user: User,
    record_type: str = "proposal",
    *,
    from_proposal: TreatmentRecord | None = None,
) -> dict[str, Any]:
    """Build initial structured Treatment Proposal or Final Treatment Report payload."""
    rtype = _clean_type(record_type)
    studio = get_studio_profile(db)
    client = obj.client
    latest_cr = get_latest_final_report(db, obj.id)

    prop_vals: dict[str, str] = {}
    source_prop_id: int | None = None
    tp_ref_text = ""
    linked_cr_id: int | None = latest_cr.id if latest_cr is not None else None
    cr_ref_text = (
        f"{latest_cr.report_number or f'CR-{obj.accession_number}-{latest_cr.id}'} "
        f"({latest_cr.checked_date.isoformat()})"
        if latest_cr is not None
        else ""
    )

    if rtype == "report" and from_proposal is not None and from_proposal.object_id == obj.id:
        source_prop_id = from_proposal.id
        prop_vals = _extract_block_values(from_proposal.record_data_json)
        tp_ref_text = f"{from_proposal.record_number} ({from_proposal.record_date.isoformat()})"
        if from_proposal.condition_report_id is not None:
            linked_cr = db.get(ConditionReport, from_proposal.condition_report_id)
            if linked_cr is not None and linked_cr.object_id == obj.id:
                linked_cr_id = linked_cr.id
                cr_ref_text = (
                    f"{linked_cr.report_number or f'CR-{obj.accession_number}-{linked_cr.id}'} "
                    f"({linked_cr.checked_date.isoformat()})"
                )

    def _blk(key: str, label: str, btype: str = "line", val: str = "") -> dict[str, str]:
        return {"id": _short_uid("b"), "k": key, "l": label, "t": btype, "v": val or ""}

    rec_num = suggest_next_treatment_number(db, obj, rtype)
    today_iso = date.today().isoformat()
    initial_cond_sum = (
        prop_vals.get("cond_sum")
        or (latest_cr.summary_notes if latest_cr and latest_cr.summary_notes else "")
        or obj.condition_notes
        or ""
    )

    if rtype == "proposal":
        details_blocks = [
            _blk("num", "Proposal Number", "line", rec_num),
            _blk("cons", "Conservator", "line", current_user.display_name),
            _blk("date", "Date", "date", today_iso),
            _blk("cr_ref", "Referenced Condition Report", "line", cr_ref_text),
            _blk("timeline", "Estimated Timeline", "line", ""),
            _blk("fee", "Fee / Cost Estimate", "line", ""),
        ]
        narrative_section = {
            "id": _short_uid("s"),
            "t": "Proposed Treatment",
            "pb": False,
            "b": [
                _blk("cond_sum", "Condition Summary", "area", initial_cond_sum),
                _blk("goals", "Treatment Objectives", "area", ""),
                _blk("steps", "Proposed Treatment Steps", "area", ""),
                _blk("mat_prop", "Proposed Materials & Methods", "area", ""),
                _blk("risks", "Limitations & Special Considerations", "area", ""),
            ],
        }
        include_sigs = True
        terms = studio["default_proposal_terms"]
    else:
        details_blocks = [
            _blk("num", "Report Number", "line", rec_num),
            _blk("cons", "Conservator", "line", current_user.display_name),
            _blk("date", "Completion Date", "date", today_iso),
            _blk("hours", "Treatment Hours / Dates", "line", ""),
            _blk("cr_ref", "Referenced Condition Report", "line", cr_ref_text),
            _blk("tp_ref", "Referenced Proposal", "line", tp_ref_text),
        ]
        narrative_section = {
            "id": _short_uid("s"),
            "t": "Treatment Record",
            "pb": False,
            "b": [
                _blk("before_cond", "Condition Before Treatment", "area", initial_cond_sum),
                _blk("performed", "Treatment Performed", "area", prop_vals.get("steps", "")),
                _blk("materials_used", "Materials & Solvents Used", "area", prop_vals.get("mat_prop", "")),
                _blk("after_cond", "Post-Treatment Condition & Preventive Care", "area", ""),
            ],
        }
        include_sigs = False
        terms = ""

    sections = [
        {"id": _short_uid("s"), "t": "Details", "pb": False, "b": details_blocks},
        {
            "id": _short_uid("s"),
            "t": "Client",
            "pb": False,
            "b": [
                _blk("client", "Client", "line", client.name if client else ""),
                _blk("contact", "Contact Person", "line", (client.contact_person or "") if client else ""),
                _blk("email", "Email", "line", (client.email or "") if client else ""),
                _blk("phone", "Phone", "line", (client.phone or "") if client else ""),
            ],
        },
        {
            "id": _short_uid("s"),
            "t": "Object",
            "pb": False,
            "b": [
                _blk("acc", "Object / Job No.", "line", obj.accession_number),
                _blk("client_ref", "Client Ref No.", "line", obj.client_reference or ""),
                _blk("title", "Title", "line", obj.title or ""),
                _blk("maker", "Artist / Maker", "line", obj.maker or ""),
                _blk("period", "Date / Period", "line", obj.date_display or ""),
                _blk("mat", "Materials", "line", obj.medium or ""),
                _blk("dim", "Dimensions", "line", obj.dimensions or ""),
            ],
        },
        narrative_section,
    ]

    return {
        "record_type": rtype,
        "title": DEFAULT_TREATMENT_TITLES[rtype],
        "status": "final",
        "authorization_status": "pending" if rtype == "proposal" else "n/a",
        "condition_report_id": linked_cr_id,
        "source_proposal_id": source_prop_id,
        "post_treatment_condition": obj.condition or "Good",
        "approved_by": "",
        "approved_date": "",
        "include_signatures": include_sigs,
        "terms_text": terms,
        "sig": {
            "client_printed_name": ((client.contact_person or client.name) if client else ""),
            "client_title": "",
            "conservator_printed_name": current_user.display_name,
            "conservator_title": "Conservator",
        },
        "lh": [
            studio["institution_name"],
            studio["studio_address"],
            studio["studio_phone"],
            studio["studio_email"],
            studio["studio_website"],
        ],
        "ac": studio["studio_accent_color"] or DEFAULT_STUDIO_ACCENT_COLOR,
        "s": sections,
        "p": [],
    }


def hydrate_treatment_payload(
    db: Session,
    obj: CollectionObject,
    record: TreatmentRecord,
) -> dict[str, Any]:
    """Hydrate a saved TreatmentRecord payload with live disk-backed image URLs."""
    parsed: dict[str, Any] | None = None
    if record.record_data_json:
        try:
            raw = json.loads(record.record_data_json)
            if isinstance(raw, dict) and isinstance(raw.get("s"), list):
                parsed = raw
        except json.JSONDecodeError:
            parsed = None

    if parsed is None:
        studio = get_studio_profile(db)
        parsed = {
            "lh": [
                studio["institution_name"],
                studio["studio_address"],
                studio["studio_phone"],
                studio["studio_email"],
                studio["studio_website"],
            ],
            "ac": studio["studio_accent_color"] or DEFAULT_STUDIO_ACCENT_COLOR,
            "s": [],
            "p": [],
            "sig": {},
        }

    img_map = {im.id: im for im in obj.images}
    hydrated_photos: list[dict[str, Any]] = []
    for raw_p in parsed.get("p", []):
        if not isinstance(raw_p, dict):
            continue
        try:
            img_id = int(raw_p.get("image_id"))
        except (TypeError, ValueError):
            continue
        im = img_map.get(img_id)
        if im is None:
            continue
        hydrated_photos.append(
            {
                **raw_p,
                "image_id": im.id,
                "preview_url": f"/objects/{obj.id}/images/{im.id}/preview",
                "full_url": f"/media/{im.file_path}",
                "thumb_url": f"/media/{im.thumb_path}",
                "w": im.width or 1200,
                "h": im.height or 900,
                "filename": im.original_filename,
            }
        )

    raw_lh = parsed.get("lh")
    if isinstance(raw_lh, list):
        lh = [str(x or "") for x in (raw_lh + ["", "", "", "", ""])[:5]]
    else:
        studio = get_studio_profile(db)
        lh = [
            studio["institution_name"],
            studio["studio_address"],
            studio["studio_phone"],
            studio["studio_email"],
            studio["studio_website"],
        ]

    raw_sig = parsed.get("sig") if isinstance(parsed.get("sig"), dict) else {}
    return {
        "record_type": _clean_type(record.record_type),
        "title": record.title or DEFAULT_TREATMENT_TITLES[_clean_type(record.record_type)],
        "status": _clean_status(record.status),
        "authorization_status": _clean_auth_status(record.authorization_status, record.record_type),
        "condition_report_id": record.condition_report_id,
        "source_proposal_id": record.source_proposal_id,
        "post_treatment_condition": record.post_treatment_condition or (obj.condition or "Good"),
        "approved_by": record.approved_by or "",
        "approved_date": record.approved_date.isoformat() if record.approved_date else "",
        "include_signatures": bool(record.include_signatures),
        "terms_text": record.terms_text or "",
        "sig": {
            "client_printed_name": str(raw_sig.get("client_printed_name") or ""),
            "client_title": str(raw_sig.get("client_title") or ""),
            "conservator_printed_name": str(raw_sig.get("conservator_printed_name") or ""),
            "conservator_title": str(raw_sig.get("conservator_title") or ""),
        },
        "lh": lh,
        "ac": str(parsed.get("ac") or DEFAULT_STUDIO_ACCENT_COLOR),
        "s": parsed.get("s", []),
        "p": hydrated_photos,
    }


def _extract_treatment_metadata(data: dict[str, Any], rtype: str) -> dict[str, str]:
    by_key: dict[str, str] = {}
    search_parts: list[str] = []

    for sec in data.get("s", []):
        sec_title = str(sec.get("t") or "").strip()
        if sec_title:
            search_parts.append(sec_title)
        for blk in sec.get("b", []):
            key = str(blk.get("k") or "").strip()
            label = str(blk.get("l") or "").strip()
            val = str(blk.get("v") or "").strip()
            if key and key not in by_key:
                by_key[key] = val
            if label:
                search_parts.append(label)
            if val:
                search_parts.append(val)

    for p in data.get("p", []):
        cap = str(p.get("cap") or "").strip()
        if cap:
            search_parts.append(cap)
        for ann in p.get("ann", []):
            note = str(ann.get("note") or "").strip()
            if note:
                search_parts.append(note)

    summary = (
        by_key.get("steps", "").strip() or by_key.get("goals", "").strip()
        if rtype == "proposal"
        else by_key.get("performed", "").strip() or by_key.get("after_cond", "").strip()
    )

    return {
        "record_number": by_key.get("num", "").strip()[:80],
        "conservator": by_key.get("cons", "").strip()[:160],
        "record_date_raw": by_key.get("date", "").strip(),
        "fee_estimate": by_key.get("fee", "").strip()[:120],
        "estimated_timeline": by_key.get("timeline", "").strip()[:160],
        "treatment_hours": by_key.get("hours", "").strip()[:80],
        "summary_text": summary,
        "search_text": "\n".join(search_parts).strip(),
    }


def save_treatment_record(
    db: Session,
    *,
    obj: CollectionObject,
    record: TreatmentRecord | None,
    record_type: str,
    record_data_json: str,
    title: str,
    status: str,
    authorization_status: str,
    condition_report_id_raw: str,
    source_proposal_id_raw: str,
    post_treatment_condition: str,
    approved_by: str,
    approved_date_raw: str,
    include_signatures: bool,
    terms_text: str,
    client_printed_name: str,
    client_title: str,
    conservator_printed_name: str,
    conservator_title: str,
    sync_object_status: bool,
    mark_ready_for_pickup: bool,
    update_object_condition: bool,
    user: User,
) -> TreatmentRecord:
    """Create or update a Treatment Proposal or Final Treatment Report."""
    rtype = _clean_type(record.record_type if record is not None else record_type)
    clean_status = _clean_status(status)
    clean_auth = _clean_auth_status(authorization_status, rtype)

    clean_data = sanitize_report_data(db, obj, record_data_json)
    meta = _extract_treatment_metadata(clean_data, rtype)

    rec_date = _parse_iso_date(meta["record_date_raw"]) or (
        record.record_date if record is not None else date.today()
    )
    app_date = _parse_iso_date(approved_date_raw)
    if (approved_date_raw or "").strip() and app_date is None:
        raise ValueError(f"Invalid approval date '{approved_date_raw.strip()}'. Use YYYY-MM-DD.")
    if rtype == "proposal" and clean_auth == "approved" and app_date is None:
        app_date = date.today()

    linked_cr_id: int | None = None
    raw_cr = (condition_report_id_raw or "").strip()
    if raw_cr:
        if not raw_cr.isdigit():
            raise ValueError("Invalid condition report selection.")
        cr_row = db.execute(
            select(ConditionReport).where(
                ConditionReport.id == int(raw_cr),
                ConditionReport.object_id == obj.id,
            )
        ).scalar_one_or_none()
        if cr_row is None:
            raise ValueError("Selected condition report does not belong to this object.")
        linked_cr_id = cr_row.id

    src_prop_id: int | None = None
    raw_sp = (source_proposal_id_raw or "").strip()
    if rtype == "report" and raw_sp:
        if not raw_sp.isdigit():
            raise ValueError("Invalid source proposal selection.")
        sp_row = db.execute(
            select(TreatmentRecord).where(
                TreatmentRecord.id == int(raw_sp),
                TreatmentRecord.object_id == obj.id,
                TreatmentRecord.record_type == "proposal",
            )
        ).scalar_one_or_none()
        if sp_row is None:
            raise ValueError("Selected source proposal does not belong to this object.")
        src_prop_id = sp_row.id

    clean_num = meta["record_number"] or (
        record.record_number
        if record is not None and record.record_number
        else suggest_next_treatment_number(db, obj, rtype)
    )
    clean_title = (title or "").strip()[:255] or DEFAULT_TREATMENT_TITLES[rtype]
    clean_conservator = meta["conservator"] or user.display_name
    clean_terms = (terms_text or "").strip() or None
    clean_post_cond = (post_treatment_condition or "").strip()[:80] or None

    sig = {
        "client_printed_name": (client_printed_name or "").strip()[:160],
        "client_title": (client_title or "").strip()[:120],
        "conservator_printed_name": (conservator_printed_name or "").strip()[:160],
        "conservator_title": (conservator_title or "").strip()[:120],
    }
    clean_data["sig"] = sig

    extra_search = [
        clean_num,
        clean_title,
        TREATMENT_TYPE_LABELS[rtype],
        clean_conservator,
        (approved_by or "").strip(),
        clean_terms or "",
        sig["client_printed_name"],
        sig["conservator_printed_name"],
        meta["search_text"],
    ]

    is_new = record is None
    if record is None:
        record = TreatmentRecord(
            object_id=obj.id,
            record_type=rtype,
            created_by=user.id,
        )
        db.add(record)

    record.record_type = rtype
    record.record_number = clean_num
    record.title = clean_title
    record.status = clean_status
    record.authorization_status = clean_auth
    record.record_date = rec_date
    record.conservator = clean_conservator
    record.condition_report_id = linked_cr_id
    record.source_proposal_id = src_prop_id
    record.fee_estimate = meta["fee_estimate"] or None
    record.estimated_timeline = meta["estimated_timeline"] or None
    record.treatment_hours = meta["treatment_hours"] or None
    record.post_treatment_condition = clean_post_cond if rtype == "report" else None
    record.approved_by = (approved_by or "").strip()[:160] or None
    record.approved_date = app_date if rtype == "proposal" else None
    record.include_signatures = bool(include_signatures)
    record.terms_text = clean_terms
    record.summary_text = meta["summary_text"] or None
    record.record_data_json = json.dumps(clean_data, ensure_ascii=False)
    record.search_text = "\n".join(x for x in extra_search if x).strip() or None
    db.flush()

    changes: dict[str, Any] = {}
    if clean_status == "final":
        if rtype == "proposal" and sync_object_status and obj.status != COMPLETED_STATUS:
            if clean_auth == "pending" and obj.status in ("Intake / Pending", "In examination"):
                changes["status"] = {"old": obj.status, "new": "Proposal sent"}
                obj.status = "Proposal sent"
            elif clean_auth == "approved" and obj.status != "In treatment":
                changes["status"] = {"old": obj.status, "new": "In treatment"}
                obj.status = "In treatment"
        elif rtype == "report":
            if mark_ready_for_pickup and obj.status != COMPLETED_STATUS and obj.status != "Ready for pickup":
                changes["status"] = {"old": obj.status, "new": "Ready for pickup"}
                obj.status = "Ready for pickup"
            if update_object_condition and clean_post_cond:
                if obj.condition != clean_post_cond:
                    changes["condition"] = {"old": obj.condition, "new": clean_post_cond}
                    obj.condition = clean_post_cond
                if obj.needs_conservation:
                    changes["needs_conservation"] = {"old": True, "new": False}
                    obj.needs_conservation = False

    obj.version += 1
    obj.updated_by = user.id

    action_label = "Created" if is_new else "Updated"
    draft_note = "draft " if clean_status == "draft" else ""
    kind_label = "treatment report" if rtype == "report" else "treatment proposal"
    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="update",
        summary=f"{action_label} {draft_note}{kind_label} {clean_num} on {obj.accession_number}",
        changes=changes or None,
    )
    return record


def approve_treatment_proposal(
    db: Session,
    *,
    obj: CollectionObject,
    record: TreatmentRecord,
    approved_by: str = "",
    user: User,
) -> TreatmentRecord:
    """One-click client approval of a Treatment Proposal, advancing the object to 'In treatment'."""
    if record.record_type != "proposal":
        raise ValueError("Only treatment proposals can be approved.")
    record.status = "final"
    record.authorization_status = "approved"
    if record.approved_date is None:
        record.approved_date = date.today()
    signer = (
        (approved_by or "").strip()[:160]
        or record.approved_by
        or ((obj.client.contact_person or obj.client.name) if obj.client else "")
    )
    if signer:
        record.approved_by = signer

    changes: dict[str, Any] = {}
    if obj.status not in ("Ready for pickup", COMPLETED_STATUS) and obj.status != "In treatment":
        changes["status"] = {"old": obj.status, "new": "In treatment"}
        obj.status = "In treatment"

    obj.version += 1
    obj.updated_by = user.id
    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="update",
        summary=f"Approved treatment proposal {record.record_number} on {obj.accession_number}",
        changes=changes or None,
    )
    db.commit()
    return record


def delete_treatment_record(
    db: Session,
    *,
    obj: CollectionObject,
    record: TreatmentRecord,
    user: User,
) -> None:
    """Delete a treatment proposal or report while preserving attached images and documents."""
    label = record.record_number or f"#{record.id}"
    kind_label = "treatment report" if record.record_type == "report" else "treatment proposal"
    for doc in list(record.documents):
        doc.treatment_record_id = None
    children = db.execute(
        select(TreatmentRecord).where(TreatmentRecord.source_proposal_id == record.id)
    ).scalars().all()
    for child in children:
        child.source_proposal_id = None

    db.delete(record)
    db.flush()

    obj.version += 1
    obj.updated_by = user.id
    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="update",
        summary=f"Deleted {kind_label} {label} from {obj.accession_number}",
    )
    db.commit()
