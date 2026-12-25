"""Core Bulk Edit service: preview, single-transaction apply with optimistic locking, and batch undo."""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    AuditLog,
    CollectionObject,
    CustomFieldDefinition,
    CustomFieldValue,
    Location,
    LocationHistory,
    User,
    utcnow,
)
from app.services.audit_service import log_audit_event
from app.services.object_service import (
    _enforce_deaccession_transition,
    format_custom_field_value,
    list_custom_field_definitions,
    parse_custom_field_input,
    parse_date_years,
)


def _set_custom_field_value(
    db: Session,
    *,
    obj: CollectionObject,
    defn: CustomFieldDefinition,
    raw_value: str,
) -> None:
    v_text, v_num, v_date = parse_custom_field_input(defn, raw_value)
    existing = next((cv for cv in obj.custom_values if cv.field_id == defn.id), None)
    if v_text is None and v_num is None and v_date is None:
        if existing is not None:
            db.delete(existing)
        return
    if existing is None:
        existing = CustomFieldValue(object_id=obj.id, field_id=defn.id)
        db.add(existing)
    existing.value_text = v_text
    existing.value_number = v_num
    existing.value_date = v_date

BULK_EDITABLE_CORE_FIELDS: list[tuple[str, str, bool]] = [
    # (field_key, label, allow_clear)
    ("status", "Status", False),
    ("condition", "Condition", True),
    ("object_type", "Object type", True),
    ("maker", "Maker / culture", True),
    ("date_display", "Time Period / Circa", True),
    ("medium", "Materials", True),
    ("dimensions", "Dimensions", True),
    ("credit_line", "Credit line", True),
    ("keywords", "Keywords", True),
    ("provenance", "Provenance", True),
    ("notes", "Notes", True),
    ("condition_notes", "Condition notes", True),
]
_CORE_FIELD_MAP: dict[str, tuple[str, bool]] = {k: (lbl, clr) for k, lbl, clr in BULK_EDITABLE_CORE_FIELDS}


def _load_objects_for_bulk(db: Session, object_ids: list[int]) -> list[CollectionObject]:
    if not object_ids:
        return []
    stmt = (
        select(CollectionObject)
        .options(
            selectinload(CollectionObject.current_location),
            selectinload(CollectionObject.custom_values),
        )
        .where(CollectionObject.id.in_(object_ids))
        .order_by(CollectionObject.accession_number.asc(), CollectionObject.id.asc())
    )
    return list(db.execute(stmt).scalars().all())


def _get_field_display_and_raw(
    obj: CollectionObject,
    field: str,
    custom_defs_by_id: dict[int, CustomFieldDefinition],
) -> tuple[str, Any]:
    if field.startswith("cf:"):
        fid = int(field.split(":", 1)[1])
        defn = custom_defs_by_id.get(fid)
        if defn is None:
            raise ValueError("Custom field not found.")
        cv = next((c for c in obj.custom_values if c.field_id == fid), None)
        val = format_custom_field_value(defn, cv)
        return val or "—", val
    if field not in _CORE_FIELD_MAP:
        raise ValueError(f"Field '{field}' cannot be bulk edited.")
    val = getattr(obj, field, None)
    return (str(val) if val not in (None, "") else "—"), val


def _compute_new_value(
    *,
    action: str,
    field: str,
    old_val: Any,
    new_value: str,
    find_text: str,
    replace_text: str,
) -> Any:
    if action == "clear_field":
        if not field.startswith("cf:") and not _CORE_FIELD_MAP[field][1]:
            raise ValueError(f"Field '{_CORE_FIELD_MAP[field][0]}' cannot be cleared.")
        return "" if field.startswith("cf:") else None
    if action == "set_field":
        clean = (new_value or "").strip()
        if field == "status" and not clean:
            raise ValueError("Status cannot be empty.")
        return clean if field.startswith("cf:") else (clean or None)
    if action == "find_replace":
        if not find_text:
            raise ValueError("Enter text to find for find-and-replace.")
        old_str = "" if old_val is None else str(old_val)
        replaced = old_str.replace(find_text, replace_text or "")
        return replaced if field.startswith("cf:") else (replaced or None)
    raise ValueError(f"Unsupported bulk edit action '{action}'.")


def preview_bulk_edit(
    db: Session,
    *,
    object_ids: list[int],
    action: str,
    field: str = "",
    new_value: str = "",
    find_text: str = "",
    replace_text: str = "",
    location_id: int | None = None,
    move_reason: str = "",
    sample_limit: int = 12,
    user: User | None = None,
) -> dict[str, Any]:
    """Compute a dry-run preview of a bulk edit action and snapshot each object's version."""
    objs = _load_objects_for_bulk(db, object_ids)
    if not objs:
        raise ValueError("Select at least one object to bulk edit.")

    custom_defs = list_custom_field_definitions(db)
    custom_defs_by_id = {d.id: d for d in custom_defs}

    target_loc: Location | None = None
    field_label = ""
    if action == "set_location":
        if location_id is not None:
            target_loc = db.get(Location, location_id)
            if target_loc is None:
                raise ValueError("Selected location not found.")
        field_label = "Current location"
    else:
        if field.startswith("cf:"):
            fid = int(field.split(":", 1)[1])
            defn = custom_defs_by_id.get(fid)
            if defn is None:
                raise ValueError("Custom field not found.")
            field_label = defn.label
        elif field in _CORE_FIELD_MAP:
            field_label = _CORE_FIELD_MAP[field][0]
        else:
            raise ValueError("Choose a valid field to edit.")

    sample_rows: list[dict[str, Any]] = []
    version_map: dict[int, int] = {}
    affected_count = 0

    for obj in objs:
        version_map[obj.id] = obj.version
        if action == "set_location":
            before_str = obj.current_location.full_path if obj.current_location else "Unassigned"
            after_str = target_loc.full_path if target_loc else "Unassigned"
            changed = (obj.current_location_id or None) != (target_loc.id if target_loc else None)
        else:
            before_str, old_raw = _get_field_display_and_raw(obj, field, custom_defs_by_id)
            new_raw = _compute_new_value(
                action=action,
                field=field,
                old_val=old_raw,
                new_value=new_value,
                find_text=find_text,
                replace_text=replace_text,
            )
            if field == "status":
                new_clean = str(new_raw or "").strip()
                old_clean = str(old_raw or "").strip()
                if new_clean.lower() == "deaccessioned" and old_clean.lower() != "deaccessioned":
                    raise ValueError(
                        "Deaccessioning requires administrator confirmation via the Deaccession dialog "
                        "and cannot be applied via bulk edit."
                    )
                if (
                    old_clean.lower() == "deaccessioned"
                    and new_clean.lower() != "deaccessioned"
                    and user is not None
                    and user.role != "admin"
                ):
                    raise ValueError(
                        "Only administrators can restore a deaccessioned object to active status."
                    )
            elif field == "date_display":
                parse_date_years(new_raw)
            elif new_raw not in (None, "") and (old_raw or "") != (new_raw or ""):
                from app.services.vocabulary_service import (
                    CUSTOM_FIELD_PREFIX,
                    validate_and_normalize_strict_vocabulary_value,
                )

                v_target = (
                    f"{CUSTOM_FIELD_PREFIX}{field.split(':', 1)[1]}"
                    if field.startswith("cf:")
                    else field
                )
                new_raw = validate_and_normalize_strict_vocabulary_value(
                    db, target_field=v_target, raw_value=str(new_raw)
                )
            after_str = str(new_raw) if new_raw not in (None, "") else "—"
            changed = (old_raw or "") != (new_raw or "")

        if changed:
            affected_count += 1
        if len(sample_rows) < sample_limit:
            sample_rows.append(
                {
                    "id": obj.id,
                    "accession_number": obj.accession_number,
                    "title": obj.title,
                    "before": before_str,
                    "after": after_str,
                    "changed": changed,
                }
            )

    return {
        "total_selected": len(objs),
        "affected_count": affected_count,
        "field_label": field_label,
        "sample_rows": sample_rows,
        "version_map": version_map,
        "move_reason": (move_reason or "").strip(),
    }


def apply_bulk_edit(
    db: Session,
    *,
    object_ids: list[int],
    version_map: dict[int, int],
    action: str,
    field: str = "",
    new_value: str = "",
    find_text: str = "",
    replace_text: str = "",
    location_id: int | None = None,
    move_reason: str = "",
    user: User,
) -> dict[str, Any]:
    """Apply a bulk edit in one transaction, skipping any object whose version changed concurrently."""
    objs = _load_objects_for_bulk(db, object_ids)
    if not objs:
        raise ValueError("No objects found for bulk edit.")

    custom_defs = list_custom_field_definitions(db)
    custom_defs_by_id = {d.id: d for d in custom_defs}

    target_loc: Location | None = None
    if action == "set_location" and location_id is not None:
        target_loc = db.get(Location, location_id)
        if target_loc is None:
            raise ValueError("Selected location not found.")

    batch_id = uuid.uuid4().hex[:16]
    updated_count = 0
    unchanged_count = 0
    skipped_conflicts: list[dict[str, Any]] = []
    now = utcnow()
    clean_reason = (move_reason or "").strip()[:255] or "Bulk location move"

    for obj in objs:
        expected_v = version_map.get(obj.id)
        if expected_v is not None and obj.version != expected_v:
            skipped_conflicts.append(
                {"id": obj.id, "accession_number": obj.accession_number, "title": obj.title}
            )
            continue

        if action == "set_location":
            old_loc_id = obj.current_location_id
            new_loc_id = target_loc.id if target_loc else None
            if old_loc_id == new_loc_id:
                unchanged_count += 1
                continue
            old_label = obj.current_location.full_path if obj.current_location else "Unassigned"
            new_label = target_loc.full_path if target_loc else "Unassigned"
            obj.current_location_id = new_loc_id
            obj.version += 1
            obj.updated_by = user.id
            obj.updated_at = now
            db.add(
                LocationHistory(
                    object_id=obj.id,
                    from_location_id=old_loc_id,
                    to_location_id=new_loc_id,
                    from_location_text=old_label,
                    to_location_text=new_label,
                    moved_by=user.id,
                    moved_at=now,
                    reason=clean_reason,
                )
            )
            log_audit_event(
                db,
                user=user,
                entity_type="object",
                entity_id=obj.id,
                action="bulk_update",
                summary=f"Bulk moved {obj.accession_number} from '{old_label}' to '{new_label}'",
                changes={
                    "current_location_id": {"old": old_loc_id, "new": new_loc_id},
                    "_meta": {"new_version": obj.version, "field": "current_location_id"},
                },
                batch_id=batch_id,
            )
            updated_count += 1
        else:
            _, old_raw = _get_field_display_and_raw(obj, field, custom_defs_by_id)
            new_raw = _compute_new_value(
                action=action,
                field=field,
                old_val=old_raw,
                new_value=new_value,
                find_text=find_text,
                replace_text=replace_text,
            )
            if (old_raw or "") == (new_raw or ""):
                unchanged_count += 1
                continue

            if field == "status":
                new_raw = _enforce_deaccession_transition(
                    old_status=old_raw, new_status=str(new_raw or ""), user=user
                )
            elif new_raw not in (None, ""):
                from app.services.vocabulary_service import (
                    CUSTOM_FIELD_PREFIX,
                    validate_and_normalize_strict_vocabulary_value,
                )

                v_target = (
                    f"{CUSTOM_FIELD_PREFIX}{field.split(':', 1)[1]}"
                    if field.startswith("cf:")
                    else field
                )
                new_raw = validate_and_normalize_strict_vocabulary_value(
                    db, target_field=v_target, raw_value=str(new_raw)
                )

            change_log_entry: dict[str, Any] = {
                field: {"old": old_raw, "new": new_raw},
                "_meta": {"new_version": obj.version + 1, "field": field},
            }

            if field.startswith("cf:"):
                fid = int(field.split(":", 1)[1])
                defn = custom_defs_by_id[fid]
                _set_custom_field_value(db, obj=obj, defn=defn, raw_value=str(new_raw or ""))
                field_label = defn.label
            elif field == "date_display":
                old_start, old_end = obj.date_start, obj.date_end
                new_start, new_end = parse_date_years(new_raw)
                obj.date_display = new_raw
                obj.date_start = new_start
                obj.date_end = new_end
                change_log_entry["date_start"] = {"old": old_start, "new": new_start}
                change_log_entry["date_end"] = {"old": old_end, "new": new_end}
                field_label = _CORE_FIELD_MAP[field][0]
            else:
                setattr(obj, field, new_raw)
                field_label = _CORE_FIELD_MAP[field][0]

            obj.version += 1
            obj.updated_by = user.id
            obj.updated_at = now
            log_audit_event(
                db,
                user=user,
                entity_type="object",
                entity_id=obj.id,
                action="bulk_update",
                summary=f"Bulk updated {field_label} on {obj.accession_number}",
                changes=change_log_entry,
                batch_id=batch_id,
            )
            updated_count += 1

    db.commit()
    return {
        "batch_id": batch_id,
        "updated_count": updated_count,
        "unchanged_count": unchanged_count,
        "skipped_conflicts": skipped_conflicts,
    }


def undo_bulk_edit(db: Session, *, batch_id: str, user: User) -> dict[str, Any]:
    """Undo a bulk edit batch, restoring old values for objects unchanged since the batch."""
    entries = list(
        db.execute(
            select(AuditLog)
            .where(AuditLog.batch_id == batch_id, AuditLog.action == "bulk_update")
            .order_by(AuditLog.id.asc())
        )
        .scalars()
        .all()
    )
    if not entries:
        raise LookupError("Bulk edit batch not found.")

    already_undone = db.execute(
        select(AuditLog.id).where(AuditLog.batch_id == batch_id, AuditLog.action == "bulk_undo").limit(1)
    ).first()
    if already_undone is not None:
        raise ValueError("This bulk edit batch has already been undone.")

    custom_defs_by_id = {d.id: d for d in list_custom_field_definitions(db)}
    restored_count = 0
    skipped_conflicts: list[dict[str, Any]] = []
    now = utcnow()

    for entry in entries:
        if not entry.entity_id or not entry.changes_json:
            continue
        obj = db.get(CollectionObject, int(entry.entity_id))
        if obj is None:
            continue
        changes = json.loads(entry.changes_json)
        meta = changes.get("_meta") or {}
        expected_post_version = meta.get("new_version")
        field = meta.get("field")
        if expected_post_version is not None and obj.version != int(expected_post_version):
            skipped_conflicts.append(
                {"id": obj.id, "accession_number": obj.accession_number, "title": obj.title}
            )
            continue

        if not field or field not in changes:
            continue
        old_val = changes[field].get("old")

        if field == "current_location_id":
            prev_loc_id = obj.current_location_id
            prev_loc = db.get(Location, prev_loc_id) if prev_loc_id is not None else None
            restored_loc_id = int(old_val) if old_val is not None else None
            restored_loc = db.get(Location, restored_loc_id) if restored_loc_id is not None else None
            obj.current_location_id = restored_loc_id
            db.add(
                LocationHistory(
                    object_id=obj.id,
                    from_location_id=prev_loc_id,
                    to_location_id=restored_loc_id,
                    from_location_text=prev_loc.full_path if prev_loc else "Unassigned",
                    to_location_text=restored_loc.full_path if restored_loc else "Unassigned",
                    moved_by=user.id,
                    moved_at=now,
                    reason=f"Undo bulk move ({batch_id})",
                )
            )
        elif field.startswith("cf:"):
            fid = int(field.split(":", 1)[1])
            defn = custom_defs_by_id.get(fid)
            if defn is not None:
                _set_custom_field_value(db, obj=obj, defn=defn, raw_value=str(old_val or ""))
        elif field == "date_display":
            obj.date_display = old_val
            if "date_start" in changes or "date_end" in changes:
                obj.date_start = (changes.get("date_start") or {}).get("old")
                obj.date_end = (changes.get("date_end") or {}).get("old")
            else:
                obj.date_start, obj.date_end = parse_date_years(old_val)
        elif field == "status":
            if (
                str(old_val or "").strip().lower() == "deaccessioned"
                or str(obj.status or "").strip().lower() == "deaccessioned"
            ) and user.role != "admin":
                raise ValueError("Only administrators can modify deaccessioned status.")
            obj.status = old_val
        else:
            setattr(obj, field, old_val)

        obj.version += 1
        obj.updated_by = user.id
        obj.updated_at = now
        log_audit_event(
            db,
            user=user,
            entity_type="object",
            entity_id=obj.id,
            action="bulk_undo",
            summary=f"Undid bulk edit ({batch_id}) on {obj.accession_number}",
            changes={field: {"old": changes[field].get("new"), "new": old_val}},
            batch_id=batch_id,
        )
        restored_count += 1

    db.commit()
    return {
        "batch_id": batch_id,
        "restored_count": restored_count,
        "skipped_conflicts": skipped_conflicts,
    }


def list_recent_bulk_batches(db: Session, *, limit: int = 12) -> list[dict[str, Any]]:
    """Return recent bulk edit batches with counts and undo status."""
    rows = list(
        db.execute(
            select(AuditLog)
            .where(AuditLog.batch_id.is_not(None), AuditLog.action.in_(["bulk_update", "bulk_undo"]))
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(400)
        )
        .scalars()
        .all()
    )
    undone_batches = {r.batch_id for r in rows if r.action == "bulk_undo" and r.batch_id}
    grouped: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r.action != "bulk_update" or not r.batch_id:
            continue
        if r.batch_id not in grouped:
            grouped[r.batch_id] = {
                "batch_id": r.batch_id,
                "created_at": r.created_at,
                "username": r.username_snapshot,
                "summary": r.summary,
                "count": 0,
                "undone": r.batch_id in undone_batches,
            }
        grouped[r.batch_id]["count"] += 1
        if len(grouped) >= limit:
            break
    return list(grouped.values())
