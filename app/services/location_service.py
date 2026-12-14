"""Managed location hierarchy and object movement history service."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import CollectionObject, Location, LocationHistory, User, utcnow
from app.services.audit_service import log_audit_event


def build_location_tree(locations: list[Location]) -> list[dict[str, object]]:
    """Order locations depth-first as a visual hierarchy with `depth` and indented `tree_label`."""
    by_id = {loc.id: loc for loc in locations}
    children_map: dict[int | None, list[Location]] = {}
    for loc in locations:
        pid = loc.parent_id if loc.parent_id in by_id else None
        children_map.setdefault(pid, []).append(loc)
    for siblings in children_map.values():
        siblings.sort(key=lambda item: (item.name.lower(), item.id))

    ordered: list[dict[str, object]] = []
    visited: set[int] = set()

    def _walk(parent_id: int | None, depth: int) -> None:
        for node in children_map.get(parent_id, []):
            if node.id in visited:
                continue
            visited.add(node.id)
            prefix = ("\u00a0\u00a0\u00a0" * depth) + ("└─ " if depth > 0 else "")
            ordered.append(
                {
                    "location": node,
                    "id": node.id,
                    "name": node.name,
                    "full_path": node.full_path,
                    "depth": depth,
                    "tree_label": f"{prefix}{node.name}",
                }
            )
            _walk(node.id, depth + 1)

    _walk(None, 0)
    return ordered


def list_active_locations(db: Session) -> list[Location]:
    """Return all active locations in depth-first hierarchical tree order."""
    stmt = (
        select(Location)
        .where(Location.is_active.is_(True))
        .order_by(Location.full_path.asc())
    )
    locs = list(db.execute(stmt).scalars().all())
    tree = build_location_tree(locs)
    result: list[Location] = []
    for entry in tree:
        loc = entry["location"]
        assert isinstance(loc, Location)
        # Attach non-persistent display attributes for clean indented <select> rendering
        setattr(loc, "tree_depth", entry["depth"])
        setattr(loc, "tree_label", entry["tree_label"])
        result.append(loc)
    return result


def create_location(
    db: Session,
    *,
    name: str,
    parent_id: int | None = None,
    notes: str | None = None,
    user: User | None = None,
) -> Location:
    """Create a managed location node in the hierarchy."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Location name is required.")

    parent: Location | None = None
    if parent_id:
        parent = db.get(Location, parent_id)
        if parent is None:
            raise ValueError("Selected parent location was not found.")

    full_path = f"{parent.full_path} > {clean_name}" if parent else clean_name
    existing = db.execute(
        select(Location).where(Location.full_path == full_path)
    ).scalar_one_or_none()
    if existing is not None:
        if not existing.is_active:
            existing.is_active = True
            db.commit()
        return existing

    loc = Location(
        name=clean_name,
        full_path=full_path,
        parent_id=parent.id if parent else None,
        notes=(notes or "").strip() or None,
        is_active=True,
    )
    db.add(loc)
    db.flush()
    log_audit_event(
        db,
        user=user,
        entity_type="location",
        entity_id=loc.id,
        action="create",
        summary=f"Created location '{full_path}'",
    )
    db.commit()
    db.refresh(loc)
    return loc


def move_object_location(
    db: Session,
    *,
    obj: CollectionObject,
    to_location_id: int | None,
    reason: str | None,
    user: User,
) -> LocationHistory:
    """Atomically move an object to a new location and record movement history."""
    if to_location_id is None:
        raise ValueError("Please choose a destination location.")

    to_loc = db.get(Location, to_location_id)
    if to_loc is None or not to_loc.is_active:
        raise ValueError("Destination location does not exist.")

    from_loc = db.get(Location, obj.current_location_id) if obj.current_location_id else None
    from_text = from_loc.full_path if from_loc else None
    to_text = to_loc.full_path

    clean_reason = (reason or "").strip() or None
    now = utcnow()

    history = LocationHistory(
        object_id=obj.id,
        from_location_id=from_loc.id if from_loc else None,
        to_location_id=to_loc.id,
        from_location_text=from_text,
        to_location_text=to_text,
        moved_by=user.id,
        moved_at=now,
        reason=clean_reason,
    )
    db.add(history)

    obj.current_location_id = to_loc.id
    obj.updated_by = user.id
    obj.updated_at = now
    obj.version += 1

    log_audit_event(
        db,
        user=user,
        entity_type="object",
        entity_id=obj.id,
        action="move",
        summary=f"Moved {obj.accession_number} from '{from_text or 'Unassigned'}' to '{to_text}'",
        changes={"current_location": {"old": from_text, "new": to_text}},
    )
    db.commit()
    db.refresh(history)
    return history


def list_object_location_history(db: Session, object_id: int) -> list[dict[str, object]]:
    """Return location history entries for an object, newest first, with user names."""
    stmt = (
        select(LocationHistory, User)
        .outerjoin(User, User.id == LocationHistory.moved_by)
        .where(LocationHistory.object_id == object_id)
        .order_by(LocationHistory.moved_at.desc(), LocationHistory.id.desc())
    )
    rows = db.execute(stmt).all()
    return [
        {
            "id": hist.id,
            "from_location": hist.from_location_text or "Unassigned",
            "to_location": hist.to_location_text,
            "moved_at": hist.moved_at,
            "moved_by": usr.display_name if usr else "System",
            "reason": hist.reason,
        }
        for hist, usr in rows
    ]


def list_all_locations_with_usage(db: Session) -> list[dict[str, object]]:
    """Return all managed locations (active and archived) with current object and sub-location counts."""
    locs = list(db.execute(select(Location).order_by(Location.full_path.asc())).scalars().all())
    obj_counts = {
        lid: int(cnt)
        for lid, cnt in db.execute(
            select(CollectionObject.current_location_id, func.count(CollectionObject.id))
            .where(CollectionObject.current_location_id.is_not(None))
            .group_by(CollectionObject.current_location_id)
        ).all()
    }
    child_counts = {
        pid: int(cnt)
        for pid, cnt in db.execute(
            select(Location.parent_id, func.count(Location.id))
            .where(Location.parent_id.is_not(None))
            .group_by(Location.parent_id)
        ).all()
    }
    tree = build_location_tree(locs)
    return [
        {
            "location": entry["location"],
            "depth": entry["depth"],
            "tree_label": entry["tree_label"],
            "object_count": obj_counts.get(entry["id"], 0),
            "child_count": child_counts.get(entry["id"], 0),
        }
        for entry in tree
    ]


def _refresh_descendant_paths(db: Session, parent: Location) -> None:
    """Recursively update full_path on all child locations beneath `parent`."""
    children = list(
        db.execute(select(Location).where(Location.parent_id == parent.id)).scalars().all()
    )
    for child in children:
        child.full_path = f"{parent.full_path} > {child.name}"[:500]
        _refresh_descendant_paths(db, child)


def update_location(
    db: Session,
    *,
    location_id: int,
    name: str,
    parent_id: int | None,
    notes: str | None,
    is_active: bool,
    user: User,
) -> Location:
    """Rename, re-parent, update notes, or archive/restore a managed location."""
    loc = db.get(Location, location_id)
    if loc is None:
        raise LookupError("Location not found.")

    clean_name = (name or "").strip()[:120]
    if not clean_name:
        raise ValueError("Location name is required.")

    parent: Location | None = None
    if parent_id:
        if parent_id == loc.id:
            raise ValueError("A location cannot be placed inside itself.")
        parent = db.get(Location, parent_id)
        if parent is None:
            raise ValueError("Selected parent location was not found.")
        # Prevent hierarchy cycles
        cursor: Location | None = parent
        while cursor is not None:
            if cursor.id == loc.id:
                raise ValueError("Cannot move a parent location inside one of its own sub-locations.")
            cursor = db.get(Location, cursor.parent_id) if cursor.parent_id else None

    new_full_path = (f"{parent.full_path} > {clean_name}" if parent else clean_name)[:500]
    conflict = db.execute(
        select(Location).where(
            func.lower(Location.full_path) == new_full_path.lower(),
            Location.id != loc.id,
        )
    ).scalar_one_or_none()
    if conflict is not None:
        raise ValueError(f"Another location already uses the path '{new_full_path}'.")

    old_path = loc.full_path
    old_active = loc.is_active
    loc.name = clean_name
    loc.parent_id = parent.id if parent else None
    loc.full_path = new_full_path
    loc.notes = (notes or "").strip() or None
    loc.is_active = bool(is_active)

    if old_path != new_full_path:
        _refresh_descendant_paths(db, loc)

    log_audit_event(
        db,
        user=user,
        entity_type="location",
        entity_id=loc.id,
        action="update",
        summary=f"Updated location '{new_full_path}'",
        changes={
            k: v
            for k, v in {
                "full_path": {"old": old_path, "new": new_full_path} if old_path != new_full_path else None,
                "is_active": {"old": old_active, "new": loc.is_active} if old_active != loc.is_active else None,
            }.items()
            if v is not None
        }
        or None,
    )
    db.commit()
    db.refresh(loc)
    return loc


def delete_unused_location(db: Session, *, location_id: int, user: User) -> None:
    """Permanently delete an unused location node (0 assigned objects and 0 sub-locations)."""
    loc = db.get(Location, location_id)
    if loc is None:
        raise LookupError("Location not found.")

    obj_cnt = int(
        db.execute(
            select(func.count(CollectionObject.id)).where(CollectionObject.current_location_id == loc.id)
        ).scalar_one()
    )
    if obj_cnt > 0:
        raise ValueError(
            f"Cannot delete '{loc.full_path}' because {obj_cnt} object(s) are currently stored there. "
            "Move those objects first or archive the location instead."
        )

    child_cnt = int(
        db.execute(
            select(func.count(Location.id)).where(Location.parent_id == loc.id)
        ).scalar_one()
    )
    if child_cnt > 0:
        raise ValueError(
            f"Cannot delete '{loc.full_path}' because it has {child_cnt} sub-location(s). "
            "Delete or move its sub-locations first."
        )

    path_snapshot = loc.full_path
    db.delete(loc)
    log_audit_event(
        db,
        user=user,
        entity_type="location",
        entity_id=location_id,
        action="delete",
        summary=f"Deleted unused location '{path_snapshot}'",
    )
    db.commit()
