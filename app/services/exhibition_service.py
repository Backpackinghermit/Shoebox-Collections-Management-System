"""Exhibitions module service: CRUD, optimistic locking, object checklist items, and reordering."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, selectinload

from app.models import CollectionObject, Exhibition, ExhibitionObject, ObjectImage, User, utcnow
from app.services.audit_service import log_audit_event

VALID_EXHIBITION_STATUSES = ("planned", "current", "past")
VALID_PREP_STATUSES = ("not_started", "scheduled", "done")


class ExhibitionLockError(Exception):
    """Raised on concurrent edit version mismatch for an Exhibition."""

    def __init__(self, current_exhibition: Exhibition, updated_at: datetime) -> None:
        self.current_exhibition = current_exhibition
        ts = updated_at.strftime("%Y-%m-%d %H:%M UTC") if updated_at else "recently"
        self.message = (
            f"This exhibition was updated at {ts} while you were editing. "
            "Review the latest details before saving."
        )
        super().__init__(self.message)


def _parse_opt_date(raw: str | date | None, field_label: str) -> date | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, date):
        return raw
    clean = str(raw).strip()
    if not clean:
        return None
    try:
        return date.fromisoformat(clean)
    except ValueError as exc:
        raise ValueError(f"{field_label} must be a valid date (YYYY-MM-DD).") from exc


def list_exhibitions_for_sidebar(
    db: Session,
) -> tuple[list[tuple[Exhibition, int]], list[tuple[Exhibition, int]]]:
    """Return (active_or_planned, past) exhibitions paired with object counts."""
    rows = db.execute(
        select(Exhibition, func.count(ExhibitionObject.id))
        .outerjoin(ExhibitionObject, ExhibitionObject.exhibition_id == Exhibition.id)
        .group_by(Exhibition.id)
        .order_by(Exhibition.opens_on.is_(None).asc(), Exhibition.opens_on.desc(), Exhibition.name.asc())
    ).all()

    active_planned: list[tuple[Exhibition, int]] = []
    past: list[tuple[Exhibition, int]] = []
    for exh, cnt in rows:
        pair = (exh, int(cnt))
        if exh.status == "past":
            past.append(pair)
        else:
            active_planned.append(pair)
    return active_planned, past


def create_exhibition(
    db: Session,
    *,
    name: str,
    venue: str | None = None,
    curator: str | None = None,
    opens_on_raw: str | None = None,
    closes_on_raw: str | None = None,
    status: str = "planned",
    notes: str | None = None,
    initial_object_ids: list[int] | None = None,
    user: User,
) -> Exhibition:
    """Create a new exhibition and optionally populate initial checklist objects."""
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Exhibition name is required.")
    if len(clean_name) > 200:
        raise ValueError("Exhibition name must be 200 characters or fewer.")

    opens_on = _parse_opt_date(opens_on_raw, "Opening date")
    closes_on = _parse_opt_date(closes_on_raw, "Closing date")
    if opens_on and closes_on and closes_on < opens_on:
        raise ValueError("Closing date cannot be earlier than opening date.")

    clean_status = (status or "planned").strip().lower()
    if clean_status not in VALID_EXHIBITION_STATUSES:
        clean_status = "planned"

    now = utcnow()
    exh = Exhibition(
        name=clean_name,
        venue=(venue or "").strip()[:200] or None,
        curator=(curator or "").strip()[:160] or None,
        opens_on=opens_on,
        closes_on=closes_on,
        status=clean_status,
        notes=(notes or "").strip() or None,
        version=1,
        created_by=user.id,
        created_at=now,
        updated_at=now,
    )
    db.add(exh)
    db.flush()

    added_count = 0
    if initial_object_ids:
        seen: set[int] = set()
        for idx, oid in enumerate(initial_object_ids):
            if oid in seen or db.get(CollectionObject, oid) is None:
                continue
            seen.add(oid)
            db.add(
                ExhibitionObject(
                    exhibition_id=exh.id,
                    object_id=oid,
                    sort_order=idx,
                    prep_status="not_started",
                )
            )
            added_count += 1

    log_audit_event(
        db,
        user=user,
        entity_type="exhibition",
        entity_id=exh.id,
        action="create",
        summary=f"Created exhibition '{exh.name}' ({added_count} initial objects)",
    )
    db.commit()
    db.refresh(exh)
    return exh


def update_exhibition(
    db: Session,
    *,
    exhibition_id: int,
    expected_version: int,
    name: str,
    venue: str | None = None,
    curator: str | None = None,
    opens_on_raw: str | None = None,
    closes_on_raw: str | None = None,
    status: str = "planned",
    notes: str | None = None,
    user: User,
) -> Exhibition:
    """Update exhibition metadata with optimistic locking."""
    exh = db.get(Exhibition, exhibition_id)
    if exh is None:
        raise LookupError("Exhibition not found.")

    if exh.version != expected_version:
        raise ExhibitionLockError(exh, exh.updated_at)

    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Exhibition name is required.")

    opens_on = _parse_opt_date(opens_on_raw, "Opening date")
    closes_on = _parse_opt_date(closes_on_raw, "Closing date")
    if opens_on and closes_on and closes_on < opens_on:
        raise ValueError("Closing date cannot be earlier than opening date.")

    clean_status = (status or "planned").strip().lower()
    if clean_status not in VALID_EXHIBITION_STATUSES:
        clean_status = "planned"

    claim = db.execute(
        update(Exhibition)
        .where(Exhibition.id == exh.id, Exhibition.version == expected_version)
        .values(version=expected_version + 1)
    )
    if claim.rowcount != 1:
        db.rollback()
        fresh = db.get(Exhibition, exhibition_id)
        assert fresh is not None
        raise ExhibitionLockError(fresh, fresh.updated_at)

    updates = {
        "name": clean_name[:200],
        "venue": (venue or "").strip()[:200] or None,
        "curator": (curator or "").strip()[:160] or None,
        "opens_on": opens_on,
        "closes_on": closes_on,
        "status": clean_status,
        "notes": (notes or "").strip() or None,
    }

    changes: dict[str, dict[str, Any]] = {}
    for k, new_val in updates.items():
        old_val = getattr(exh, k)
        if old_val != new_val:
            changes[k] = {"old": old_val, "new": new_val}
            setattr(exh, k, new_val)

    exh.version = expected_version + 1
    exh.updated_at = utcnow()
    log_audit_event(
        db,
        user=user,
        entity_type="exhibition",
        entity_id=exh.id,
        action="update",
        summary=f"Updated exhibition '{exh.name}'",
        changes=changes or None,
    )
    db.commit()
    db.refresh(exh)
    return exh


def delete_exhibition(db: Session, *, exhibition_id: int, user: User) -> None:
    """Delete an exhibition checklist without deleting catalog objects."""
    exh = db.get(Exhibition, exhibition_id)
    if exh is None:
        raise LookupError("Exhibition not found.")
    name = exh.name
    db.delete(exh)
    log_audit_event(
        db,
        user=user,
        entity_type="exhibition",
        entity_id=exhibition_id,
        action="delete",
        summary=f"Deleted exhibition '{name}'",
    )
    db.commit()


def get_exhibition_checklist(
    db: Session,
    exhibition_id: int,
) -> tuple[Exhibition | None, list[dict[str, Any]]]:
    """Return an exhibition and its ordered object entries with primary thumbnails."""
    exh = db.get(Exhibition, exhibition_id)
    if exh is None:
        return None, []

    rows = db.execute(
        select(ExhibitionObject, CollectionObject)
        .join(CollectionObject, CollectionObject.id == ExhibitionObject.object_id)
        .options(selectinload(CollectionObject.current_location))
        .where(ExhibitionObject.exhibition_id == exh.id)
        .order_by(ExhibitionObject.sort_order.asc(), ExhibitionObject.id.asc())
    ).all()

    obj_ids = [obj.id for _, obj in rows]
    thumbs: dict[int, str] = {}
    if obj_ids:
        img_rows = db.execute(
            select(ObjectImage)
            .where(ObjectImage.object_id.in_(obj_ids))
            .order_by(ObjectImage.is_primary.desc(), ObjectImage.sort_order.asc(), ObjectImage.id.asc())
        ).scalars().all()
        for im in img_rows:
            if im.object_id not in thumbs:
                thumbs[im.object_id] = im.thumb_path

    items = [
        {
            "item": eo,
            "obj": obj,
            "thumb_path": thumbs.get(obj.id),
            "position": idx + 1,
        }
        for idx, (eo, obj) in enumerate(rows)
    ]
    return exh, items


def add_objects_to_exhibition(
    db: Session,
    *,
    exhibition_id: int,
    object_ids: list[int] | None = None,
    accession_numbers_raw: str = "",
    user: User,
) -> int:
    """Add objects by ID or accession number to an exhibition checklist."""
    exh = db.get(Exhibition, exhibition_id)
    if exh is None:
        raise LookupError("Exhibition not found.")

    resolved_ids: list[int] = list(object_ids or [])
    if accession_numbers_raw.strip():
        tokens = [t.strip().lower() for t in re.split(r"[,\n;]+", accession_numbers_raw) if t.strip()]
        if tokens:
            found = db.execute(
                select(CollectionObject.id).where(func.lower(CollectionObject.accession_number).in_(tokens))
            ).scalars().all()
            resolved_ids.extend(found)

    existing_oids = set(
        db.execute(
            select(ExhibitionObject.object_id).where(ExhibitionObject.exhibition_id == exh.id)
        ).scalars().all()
    )
    max_order = db.execute(
        select(func.max(ExhibitionObject.sort_order)).where(ExhibitionObject.exhibition_id == exh.id)
    ).scalar_one()
    next_order = (max_order + 1) if max_order is not None else 0

    added = 0
    for oid in resolved_ids:
        if oid in existing_oids or db.get(CollectionObject, oid) is None:
            continue
        existing_oids.add(oid)
        db.add(
            ExhibitionObject(
                exhibition_id=exh.id,
                object_id=oid,
                sort_order=next_order,
                prep_status="not_started",
            )
        )
        next_order += 1
        added += 1

    if added:
        exh.updated_at = utcnow()
        log_audit_event(
            db,
            user=user,
            entity_type="exhibition",
            entity_id=exh.id,
            action="update",
            summary=f"Added {added} object(s) to exhibition '{exh.name}'",
        )
        db.commit()
    return added


def update_exhibition_item(
    db: Session,
    *,
    exhibition_id: int,
    item_id: int,
    case_position: str | None,
    mount_type: str | None,
    prep_status: str | None,
    notes: str | None,
    user: User,
) -> ExhibitionObject:
    """Update per-object exhibition fields (case/position, mount, prep status, notes)."""
    eo = db.execute(
        select(ExhibitionObject).where(
            ExhibitionObject.id == item_id,
            ExhibitionObject.exhibition_id == exhibition_id,
        )
    ).scalar_one_or_none()
    if eo is None:
        raise LookupError("Exhibition checklist item not found.")

    clean_prep = (prep_status or eo.prep_status or "not_started").strip().lower()
    if clean_prep not in VALID_PREP_STATUSES:
        clean_prep = "not_started"

    eo.case_position = (case_position or "").strip()[:120] or None
    eo.mount_type = (mount_type or "").strip()[:120] or None
    eo.prep_status = clean_prep
    eo.notes = (notes or "").strip() or None

    exh = db.get(Exhibition, exhibition_id)
    if exh is not None:
        exh.updated_at = utcnow()

    log_audit_event(
        db,
        user=user,
        entity_type="exhibition",
        entity_id=exhibition_id,
        action="update",
        summary=f"Updated checklist details for object #{eo.object_id} in exhibition #{exhibition_id}",
    )
    db.commit()
    db.refresh(eo)
    return eo


def reorder_exhibition_items(
    db: Session,
    *,
    exhibition_id: int,
    ordered_item_ids: list[int],
    user: User,
) -> None:
    """Persist drag-and-drop or button reordering of exhibition checklist rows."""
    items = list(
        db.execute(
            select(ExhibitionObject)
            .where(ExhibitionObject.exhibition_id == exhibition_id)
            .order_by(ExhibitionObject.sort_order.asc(), ExhibitionObject.id.asc())
        ).scalars().all()
    )
    by_id = {it.id: it for it in items}
    new_sequence: list[ExhibitionObject] = []
    seen: set[int] = set()
    for iid in ordered_item_ids:
        if iid in by_id and iid not in seen:
            new_sequence.append(by_id[iid])
            seen.add(iid)
    for it in items:
        if it.id not in seen:
            new_sequence.append(it)

    for idx, it in enumerate(new_sequence):
        it.sort_order = idx

    log_audit_event(
        db,
        user=user,
        entity_type="exhibition",
        entity_id=exhibition_id,
        action="update",
        summary=f"Reordered objects in exhibition #{exhibition_id}",
    )
    db.commit()


def move_exhibition_item_step(
    db: Session,
    *,
    exhibition_id: int,
    item_id: int,
    direction: str,
    user: User,
) -> None:
    """Move a single checklist row up or down one position (accessible keyboard fallback)."""
    items = list(
        db.execute(
            select(ExhibitionObject)
            .where(ExhibitionObject.exhibition_id == exhibition_id)
            .order_by(ExhibitionObject.sort_order.asc(), ExhibitionObject.id.asc())
        ).scalars().all()
    )
    ids = [it.id for it in items]
    if item_id not in ids:
        return
    idx = ids.index(item_id)
    swap_idx = idx - 1 if direction == "up" else idx + 1
    if 0 <= swap_idx < len(ids):
        ids[idx], ids[swap_idx] = ids[swap_idx], ids[idx]
        reorder_exhibition_items(db, exhibition_id=exhibition_id, ordered_item_ids=ids, user=user)


def remove_exhibition_item(
    db: Session,
    *,
    exhibition_id: int,
    item_id: int,
    user: User,
) -> None:
    """Remove an object from an exhibition checklist."""
    eo = db.execute(
        select(ExhibitionObject).where(
            ExhibitionObject.id == item_id,
            ExhibitionObject.exhibition_id == exhibition_id,
        )
    ).scalar_one_or_none()
    if eo is None:
        return
    oid = eo.object_id
    db.delete(eo)
    log_audit_event(
        db,
        user=user,
        entity_type="exhibition",
        entity_id=exhibition_id,
        action="update",
        summary=f"Removed object #{oid} from exhibition #{exhibition_id}",
    )
    db.commit()
