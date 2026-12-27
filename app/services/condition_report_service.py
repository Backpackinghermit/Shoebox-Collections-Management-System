"""Service layer for the structured Condition Report Builder & SVG Photo Annotator."""

from __future__ import annotations

import json
import re
import uuid
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import CollectionObject, ConditionReport, CustodyReceipt, TreatmentRecord, User
from app.services.audit_service import log_audit_event
from app.services.setup_service import DEFAULT_STUDIO_ACCENT_COLOR, get_studio_profile

ALLOWED_REPORT_STATUSES = ("draft", "final")
ALLOWED_LAYOUTS = ("g", "f", "o")
ALLOWED_BLOCK_TYPES = ("line", "area", "date")
ALLOWED_ANN_TYPES = ("pin", "circle", "rect", "arrow", "free")
ALLOWED_ANN_COLORS = (
    "#d93025",
    "#e67c00",
    "#1a73e8",
    "#1e8e3e",
    "#8e24aa",
    "#202124",
)
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
MAX_FREE_POINTS = 1000
MAX_SECTIONS = 40
MAX_BLOCKS_PER_SECTION = 60
MAX_PHOTOS = 200
MAX_ANNOTATIONS_PER_PHOTO = 100


def _short_uid(prefix: str = "id") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _clamp01(value: Any) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if num != num:  # NaN guard
        return 0.0
    return round(max(0.0, min(1.0, num)), 5)


def _clean_color(raw: Any, fallback: str) -> str:
    s = str(raw or "").strip()
    return s if HEX_COLOR_RE.match(s) else fallback


def _parse_iso_date(raw: Any) -> date | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def suggest_next_report_number(db: Session, obj: CollectionObject) -> str:
    """Suggest the next sequential report number for an object."""
    existing = set(
        db.execute(
            select(ConditionReport.report_number).where(ConditionReport.object_id == obj.id)
        )
        .scalars()
        .all()
    )
    seq = len(existing) + 1
    while True:
        candidate = f"CR-{obj.accession_number}-{seq}"
        if candidate not in existing:
            return candidate
        seq += 1


def serialize_object_images(obj: CollectionObject) -> list[dict[str, Any]]:
    """Return sorted JSON-safe image descriptors for all images attached to an object."""
    ordered = sorted(obj.images, key=lambda im: (im.sort_order, im.id))
    return [
        {
            "image_id": im.id,
            "preview_url": f"/objects/{obj.id}/images/{im.id}/preview",
            "full_url": f"/media/{im.file_path}",
            "thumb_url": f"/media/{im.thumb_path}",
            "w": im.width or 1200,
            "h": im.height or 900,
            "caption": im.caption or "",
            "filename": im.original_filename,
        }
        for im in ordered
    ]


def build_default_report_data(
    db: Session,
    obj: CollectionObject,
    examiner_name: str,
    *,
    report_number: str | None = None,
    checked_date: date | None = None,
    reason: str = "",
    summary_notes: str | None = None,
    recommended_actions: str | None = None,
) -> dict[str, Any]:
    """Build an initial structured Condition Report payload pre-filled from Studio, Client, and Object."""
    studio = get_studio_profile(db)
    client = obj.client
    rep_num = (report_number or "").strip() or suggest_next_report_number(db, obj)
    chk_date = (checked_date or date.today()).isoformat()
    initial_summary = obj.condition_notes or "" if summary_notes is None else summary_notes

    def _blk(key: str, label: str, btype: str = "line", val: str = "") -> dict[str, str]:
        return {"id": _short_uid("b"), "k": key, "l": label, "t": btype, "v": val or ""}

    sections = [
        {
            "id": _short_uid("s"),
            "t": "Details",
            "pb": False,
            "b": [
                _blk("num", "Report Number", "line", rep_num),
                _blk("exam", "Examiner", "line", examiner_name),
                _blk("date", "Date", "date", chk_date),
                _blk("why", "Reason for Examination", "line", reason),
            ],
        },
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
                _blk("marks", "Marks and Labels", "line", ""),
                _blk("desc", "Description", "area", obj.description or ""),
            ],
        },
        {
            "id": _short_uid("s"),
            "t": "Condition",
            "pb": False,
            "b": [
                _blk("sum", "Condition Summary", "area", initial_summary),
                _blk("struct", "Structural Condition", "area", ""),
                _blk("surf", "Surface Condition", "area", ""),
                _blk("rec", "Handling / Preventive Care Notes", "area", recommended_actions or ""),
            ],
        },
    ]

    return {
        "lh": [
            studio["institution_name"],
            studio["studio_address"],
            studio["studio_phone"],
            studio["studio_email"],
            studio["studio_website"],
        ],
        "ac": _clean_color(studio["studio_accent_color"], DEFAULT_STUDIO_ACCENT_COLOR),
        "s": sections,
        "p": [],
    }


def _sanitize_annotation(raw: Any, used_ids: set[str]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    ann_type = str(raw.get("type") or "").strip().lower()
    if ann_type not in ALLOWED_ANN_TYPES:
        return None

    ann_id = str(raw.get("id") or "").strip()[:40] or _short_uid("a")
    if ann_id in used_ids:
        ann_id = _short_uid("a")
    used_ids.add(ann_id)

    label = str(raw.get("label") or "").strip()[:4]
    color = _clean_color(raw.get("color"), "#d93025")
    note = str(raw.get("note") or "").strip()[:500]
    detail_raw = raw.get("detailId")
    detail_id = str(detail_raw).strip()[:40] if detail_raw else None

    out: dict[str, Any] = {
        "id": ann_id,
        "type": ann_type,
        "label": label,
        "color": color,
        "note": note,
        "detailId": detail_id,
    }
    if ann_type == "pin":
        out["x"] = _clamp01(raw.get("x"))
        out["y"] = _clamp01(raw.get("y"))
    elif ann_type == "free":
        raw_pts = raw.get("pts")
        pts: list[list[float]] = []
        if isinstance(raw_pts, list):
            for pt in raw_pts[:MAX_FREE_POINTS]:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    pts.append([_clamp01(pt[0]), _clamp01(pt[1])])
        if not pts:
            return None
        out["pts"] = pts
    else:
        out["x1"] = _clamp01(raw.get("x1"))
        out["y1"] = _clamp01(raw.get("y1"))
        out["x2"] = _clamp01(raw.get("x2"))
        out["y2"] = _clamp01(raw.get("y2"))
    return out


def sanitize_report_data(
    db: Session,
    obj: CollectionObject,
    raw: str | dict[str, Any],
) -> dict[str, Any]:
    """Validate and normalize a Condition Report JSON payload against the target object."""
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("Invalid condition report payload.") from exc
    elif isinstance(raw, dict):
        payload = raw
    else:
        raise ValueError("Invalid condition report payload.")

    if not isinstance(payload, dict):
        raise ValueError("Invalid condition report payload.")

    # Letterhead (exactly 5 lines)
    raw_lh = payload.get("lh")
    lh: list[str] = []
    if isinstance(raw_lh, list):
        for i in range(5):
            val = raw_lh[i] if i < len(raw_lh) else ""
            lh.append(str(val or "").strip()[:400])
    else:
        studio = get_studio_profile(db)
        lh = [
            studio["institution_name"],
            studio["studio_address"],
            studio["studio_phone"],
            studio["studio_email"],
            studio["studio_website"],
        ]

    ac = _clean_color(payload.get("ac"), DEFAULT_STUDIO_ACCENT_COLOR)

    # Sections & blocks
    raw_sections = payload.get("s")
    if not isinstance(raw_sections, list):
        raise ValueError("Report sections are missing or invalid.")

    sections: list[dict[str, Any]] = []
    used_sec_ids: set[str] = set()
    used_blk_ids: set[str] = set()

    for raw_sec in raw_sections[:MAX_SECTIONS]:
        if not isinstance(raw_sec, dict):
            continue
        sec_id = str(raw_sec.get("id") or "").strip()[:40] or _short_uid("s")
        if sec_id in used_sec_ids:
            sec_id = _short_uid("s")
        used_sec_ids.add(sec_id)

        sec_title = str(raw_sec.get("t") or "").strip()[:160]
        pb = bool(raw_sec.get("pb", False))
        raw_blocks = raw_sec.get("b")
        blocks: list[dict[str, Any]] = []
        if isinstance(raw_blocks, list):
            for raw_blk in raw_blocks[:MAX_BLOCKS_PER_SECTION]:
                if not isinstance(raw_blk, dict):
                    continue
                blk_id = str(raw_blk.get("id") or "").strip()[:40] or _short_uid("b")
                if blk_id in used_blk_ids:
                    blk_id = _short_uid("b")
                used_blk_ids.add(blk_id)

                blk_type = str(raw_blk.get("t") or "line").strip().lower()
                if blk_type not in ALLOWED_BLOCK_TYPES:
                    blk_type = "line"
                blk_key = str(raw_blk.get("k") or "").strip()[:40]
                blk_label = str(raw_blk.get("l") or "").strip()[:200]
                blk_val = str(raw_blk.get("v") or "")
                if len(blk_val) > 50_000:
                    blk_val = blk_val[:50_000]
                blocks.append(
                    {
                        "id": blk_id,
                        "k": blk_key,
                        "l": blk_label,
                        "t": blk_type,
                        "v": blk_val,
                    }
                )
        sections.append({"id": sec_id, "t": sec_title, "pb": pb, "b": blocks})

    # Photos — verify every image_id belongs to THIS object
    valid_image_ids = {im.id for im in obj.images}
    valid_attach_ids = used_blk_ids | used_sec_ids
    raw_photos = payload.get("p")
    photos: list[dict[str, Any]] = []
    used_photo_ids: set[str] = set()

    if isinstance(raw_photos, list):
        for raw_p in raw_photos[:MAX_PHOTOS]:
            if not isinstance(raw_p, dict):
                continue
            try:
                img_id = int(raw_p.get("image_id"))
            except (TypeError, ValueError):
                continue
            if img_id not in valid_image_ids:
                continue

            pid = str(raw_p.get("id") or "").strip()[:40] or _short_uid("p")
            if pid in used_photo_ids:
                pid = _short_uid("p")
            used_photo_ids.add(pid)

            lay = str(raw_p.get("lay") or "g").strip().lower()
            if lay not in ALLOWED_LAYOUTS:
                lay = "g"
            at_raw = raw_p.get("at")
            at = str(at_raw).strip()[:40] if at_raw else None
            if at not in valid_attach_ids:
                at = None
            cap = str(raw_p.get("cap") or "").strip()[:500]

            used_ann_ids: set[str] = set()
            anns: list[dict[str, Any]] = []
            raw_anns = raw_p.get("ann")
            if isinstance(raw_anns, list):
                for raw_a in raw_anns[:MAX_ANNOTATIONS_PER_PHOTO]:
                    cleaned = _sanitize_annotation(raw_a, used_ann_ids)
                    if cleaned is not None:
                        anns.append(cleaned)

            photos.append(
                {
                    "id": pid,
                    "image_id": img_id,
                    "cap": cap,
                    "lay": lay,
                    "at": at,
                    "ann": anns,
                }
            )

    # Validate annotation detailId references & auto-upgrade parent layout to "o" when linked
    tray_photo_ids = {p["id"] for p in photos if not p["at"]}
    for p in photos:
        has_valid_detail = False
        for ann in p["ann"]:
            det_id = ann.get("detailId")
            if not det_id or det_id == p["id"] or det_id not in tray_photo_ids:
                ann["detailId"] = None
            elif not p["at"]:
                has_valid_detail = True
        if has_valid_detail and p["lay"] != "o":
            p["lay"] = "o"

    return {"lh": lh, "ac": ac, "s": sections, "p": photos}


def extract_metadata_from_report_data(data: dict[str, Any]) -> dict[str, str]:
    """Extract indexed top-level fields and concatenated full-text search content from report data."""
    by_key: dict[str, str] = {}
    search_parts: list[str] = []

    cond_narrative_fallback = ""
    for sec in data.get("s", []):
        sec_title = str(sec.get("t") or "").strip()
        if sec_title:
            search_parts.append(sec_title)
        is_cond_sec = "condition" in sec_title.lower()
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
                if is_cond_sec and blk.get("t") == "area" and not cond_narrative_fallback:
                    cond_narrative_fallback = val

    for p in data.get("p", []):
        cap = str(p.get("cap") or "").strip()
        if cap:
            search_parts.append(cap)
        for ann in p.get("ann", []):
            note = str(ann.get("note") or "").strip()
            if note:
                search_parts.append(note)

    return {
        "report_number": by_key.get("num", "").strip()[:80],
        "examiner": by_key.get("exam", "").strip()[:160],
        "checked_date_raw": by_key.get("date", "").strip(),
        "reason": by_key.get("why", "").strip()[:255],
        "summary_notes": by_key.get("sum", "").strip() or cond_narrative_fallback,
        "recommended_actions": by_key.get("rec", "").strip(),
        "search_text": "\n".join(search_parts).strip(),
    }


def hydrate_report_data(
    db: Session,
    obj: CollectionObject,
    report: ConditionReport,
) -> dict[str, Any]:
    """Return report data enriched with live disk-backed image URLs & dimensions."""
    data: dict[str, Any] | None = None
    if report.report_data_json:
        try:
            parsed = json.loads(report.report_data_json)
            if isinstance(parsed, dict) and isinstance(parsed.get("s"), list):
                data = parsed
        except json.JSONDecodeError:
            data = None

    if data is None:
        data = build_default_report_data(
            db,
            obj,
            examiner_name=report.examiner or "",
            report_number=report.report_number or f"CR-{obj.accession_number}-{report.id}",
            checked_date=report.checked_date,
            reason=report.reason or "",
            summary_notes=report.summary_notes or "",
            recommended_actions=report.recommended_actions or "",
        )

    img_map = {im.id: im for im in obj.images}
    hydrated_photos: list[dict[str, Any]] = []
    for raw_p in data.get("p", []):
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
    data["p"] = hydrated_photos
    if not isinstance(data.get("lh"), list):
        studio = get_studio_profile(db)
        data["lh"] = [
            studio["institution_name"],
            studio["studio_address"],
            studio["studio_phone"],
            studio["studio_email"],
            studio["studio_website"],
        ]
    else:
        data["lh"] = [str(x or "") for x in (data["lh"] + ["", "", "", "", ""])[:5]]
    data["ac"] = _clean_color(data.get("ac"), DEFAULT_STUDIO_ACCENT_COLOR)
    return data


def get_latest_final_report(db: Session, object_id: int) -> ConditionReport | None:
    """Return the most recent non-draft ConditionReport on an object by (checked_date, id)."""
    return db.execute(
        select(ConditionReport)
        .where(
            ConditionReport.object_id == object_id,
            ConditionReport.status != "draft",
        )
        .order_by(ConditionReport.checked_date.desc(), ConditionReport.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def sync_object_latest_condition(
    db: Session,
    obj: CollectionObject,
    *,
    report: ConditionReport | None = None,
    needs_conservation_override: bool | None = None,
) -> None:
    """Keep obj.condition / condition_notes synced to the newest non-draft report."""
    latest = get_latest_final_report(db, obj.id)
    if latest is None:
        return
    if report is None or report.id == latest.id:
        obj.condition = latest.overall_condition
        if latest.summary_notes:
            obj.condition_notes = latest.summary_notes
        if needs_conservation_override is not None:
            obj.needs_conservation = needs_conservation_override


def save_builder_condition_report(
    db: Session,
    *,
    obj: CollectionObject,
    report: ConditionReport | None,
    report_data_json: str,
    title: str,
    overall_condition: str,
    priority: str,
    next_check_date_raw: str,
    needs_conservation: bool | None,
    status: str,
    user: User,
) -> ConditionReport:
    """Create or update a structured ConditionReport from the full-width Document Canvas."""
    clean_data = sanitize_report_data(db, obj, report_data_json)
    meta = extract_metadata_from_report_data(clean_data)
    chk_date = _parse_iso_date(meta["checked_date_raw"]) or (
        report.checked_date if report is not None else date.today()
    )
    nxt_date = _parse_iso_date(next_check_date_raw)
    if (next_check_date_raw or "").strip() and nxt_date is None:
        raise ValueError(f"Invalid next check date '{next_check_date_raw.strip()}'. Use YYYY-MM-DD.")

    clean_status = status.strip().lower() if status else "final"
    if clean_status not in ALLOWED_REPORT_STATUSES:
        clean_status = "final"

    clean_title = (title or "").strip()[:255] or "Condition Report"
    clean_condition = (overall_condition or "").strip()[:80] or "Good"
    clean_priority = (priority or "").strip()[:40] or "Low"
    clean_number = meta["report_number"] or (
        report.report_number if report is not None and report.report_number else suggest_next_report_number(db, obj)
    )
    clean_examiner = meta["examiner"] or user.display_name

    serialized_json = json.dumps(clean_data, ensure_ascii=False)
    is_new = report is None
    if report is None:
        report = ConditionReport(
            object_id=obj.id,
            created_by=user.id,
        )
        db.add(report)

    report.report_number = clean_number
    report.title = clean_title
    report.reason = meta["reason"] or None
    report.status = clean_status
    report.checked_date = chk_date
    report.overall_condition = clean_condition
    report.examiner = clean_examiner
    report.summary_notes = meta["summary_notes"] or None
    report.recommended_actions = meta["recommended_actions"] or None
    report.priority = clean_priority
    report.next_check_date = nxt_date
    report.report_data_json = serialized_json
    report.search_text = meta["search_text"] or None
    db.flush()

    if clean_status == "final":
        sync_object_latest_condition(
            db,
            obj,
            report=report,
            needs_conservation_override=needs_conservation,
        )
    obj.version += 1
    obj.updated_by = user.id

    action_label = "Created" if is_new else "Updated"
    status_note = "draft " if clean_status == "draft" else ""
    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="update",
        summary=f"{action_label} {status_note}condition report {clean_number} ({clean_condition}) on {obj.accession_number}",
    )
    return report


def delete_condition_report(
    db: Session,
    *,
    obj: CollectionObject,
    report: ConditionReport,
    user: User,
) -> None:
    """Delete a condition report while preserving attached ObjectDocument and ObjectImage records."""
    label = report.report_number or f"#{report.id}"
    for doc in list(report.documents):
        doc.condition_report_id = None
    linked_receipts = db.execute(
        select(CustodyReceipt).where(CustodyReceipt.condition_report_id == report.id)
    ).scalars().all()
    for rec in linked_receipts:
        rec.condition_report_id = None
    linked_treatments = db.execute(
        select(TreatmentRecord).where(TreatmentRecord.condition_report_id == report.id)
    ).scalars().all()
    for tr in linked_treatments:
        tr.condition_report_id = None
    db.delete(report)
    db.flush()

    # Re-sync object's current condition to remaining latest final report if any
    latest = get_latest_final_report(db, obj.id)
    if latest is not None:
        obj.condition = latest.overall_condition
        if latest.summary_notes:
            obj.condition_notes = latest.summary_notes
    obj.version += 1
    obj.updated_by = user.id

    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="update",
        summary=f"Deleted condition report {label} from {obj.accession_number}",
    )
    db.commit()
