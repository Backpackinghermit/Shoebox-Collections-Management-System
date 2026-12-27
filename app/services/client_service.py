"""Core Clients service: directory, CRUD with optimistic locking, and object assignment."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, selectinload

from app.models import Client, CollectionObject, ObjectImage, User, utcnow
from app.services.audit_service import log_audit_event
from app.services.search_service import escape_like

COMPLETED_STATUS = "Completed / Returned"


class ClientLockError(Exception):
    """Raised when saving a client whose version no longer matches the database."""

    def __init__(
        self,
        *,
        current_client: Client,
        updated_by_name: str,
        updated_at: datetime,
    ) -> None:
        self.current_client = current_client
        self.updated_by_name = updated_by_name
        self.updated_at = updated_at
        ts_str = updated_at.strftime("%Y-%m-%d %H:%M UTC") if updated_at else "recently"
        msg = (
            f"This client record was updated by {updated_by_name} at {ts_str} while you were editing. "
            "Review their changes before saving."
        )
        super().__init__(msg)
        self.message = msg


def _clean_opt(val: str | None, max_len: int | None = None) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    return s[:max_len] if max_len else s


def list_all_clients(db: Session) -> list[Client]:
    """Return all clients ordered alphabetically by name."""
    stmt = select(Client).order_by(func.lower(Client.name).asc(), Client.id.asc())
    return list(db.execute(stmt).scalars().all())


def list_clients_with_counts(db: Session, *, q: str = "") -> list[dict[str, Any]]:
    """Return client directory rows with active, completed, and total object counts."""
    stmt = select(Client).order_by(func.lower(Client.name).asc(), Client.id.asc())
    clean_q = (q or "").strip()
    if clean_q:
        pat = f"%{escape_like(clean_q.lower())}%"
        stmt = stmt.where(
            or_(
                func.lower(Client.name).like(pat, escape="\\"),
                func.lower(Client.contact_person).like(pat, escape="\\"),
                func.lower(Client.email).like(pat, escape="\\"),
                func.lower(Client.phone).like(pat, escape="\\"),
                func.lower(Client.address).like(pat, escape="\\"),
                func.lower(Client.notes).like(pat, escape="\\"),
            )
        )
    clients = list(db.execute(stmt).scalars().all())
    if not clients:
        return []

    client_ids = [c.id for c in clients]
    counts_raw = db.execute(
        select(
            CollectionObject.client_id,
            CollectionObject.status,
            func.count(CollectionObject.id),
        )
        .where(CollectionObject.client_id.in_(client_ids))
        .group_by(CollectionObject.client_id, CollectionObject.status)
    ).all()

    active_counts: dict[int, int] = {}
    completed_counts: dict[int, int] = {}
    for cid, status, cnt in counts_raw:
        if cid is None:
            continue
        if status == COMPLETED_STATUS:
            completed_counts[cid] = completed_counts.get(cid, 0) + int(cnt)
        else:
            active_counts[cid] = active_counts.get(cid, 0) + int(cnt)

    rows: list[dict[str, Any]] = []
    for c in clients:
        act = active_counts.get(c.id, 0)
        comp = completed_counts.get(c.id, 0)
        rows.append(
            {
                "client": c,
                "active_count": act,
                "completed_count": comp,
                "total_count": act + comp,
            }
        )
    return rows


def get_client_detail(
    db: Session, client_id: int
) -> tuple[Client | None, list[CollectionObject], list[CollectionObject], dict[int, str]]:
    """Return (client, active_objects, completed_objects, primary_thumbs)."""
    client = db.get(Client, client_id)
    if client is None:
        return None, [], [], {}

    objects = list(
        db.execute(
            select(CollectionObject)
            .options(selectinload(CollectionObject.current_location))
            .where(CollectionObject.client_id == client_id)
            .order_by(CollectionObject.accession_number.asc(), CollectionObject.id.asc())
        )
        .scalars()
        .all()
    )

    active_objects: list[CollectionObject] = []
    completed_objects: list[CollectionObject] = []
    for obj in objects:
        if obj.status == COMPLETED_STATUS:
            completed_objects.append(obj)
        else:
            active_objects.append(obj)

    primary_thumbs: dict[int, str] = {}
    if objects:
        obj_ids = [o.id for o in objects]
        imgs = (
            db.execute(
                select(ObjectImage)
                .where(ObjectImage.object_id.in_(obj_ids))
                .order_by(
                    ObjectImage.is_primary.desc(),
                    ObjectImage.sort_order.asc(),
                    ObjectImage.id.asc(),
                )
            )
            .scalars()
            .all()
        )
        for im in imgs:
            if im.object_id not in primary_thumbs:
                primary_thumbs[im.object_id] = im.thumb_path

    return client, active_objects, completed_objects, primary_thumbs


def create_client(
    db: Session,
    *,
    name: str,
    contact_person: str | None = "",
    email: str | None = "",
    phone: str | None = "",
    address: str | None = "",
    notes: str | None = "",
    user: User | None = None,
) -> Client:
    """Create a new client record with case-insensitive name uniqueness."""
    clean_name = (name or "").strip()[:200]
    if not clean_name:
        raise ValueError("Client name is required.")

    existing = db.execute(
        select(Client.id).where(func.lower(Client.name) == clean_name.lower())
    ).scalar_one_or_none()
    if existing is not None:
        raise ValueError(f"A client named '{clean_name}' already exists.")

    now = utcnow()
    client = Client(
        name=clean_name,
        contact_person=_clean_opt(contact_person, 160),
        email=_clean_opt(email, 255),
        phone=_clean_opt(phone, 80),
        address=_clean_opt(address),
        notes=_clean_opt(notes),
        version=1,
        created_at=now,
        created_by=user.id if user else None,
        updated_at=now,
        updated_by=user.id if user else None,
    )
    db.add(client)
    db.flush()
    log_audit_event(
        db,
        user=user,
        entity_type="client",
        entity_id=client.id,
        action="create",
        summary=f"Created client '{client.name}'",
    )
    db.commit()
    db.refresh(client)
    return client


def get_or_create_client_by_name(
    db: Session,
    *,
    name: str,
    user: User | None = None,
    auto_commit: bool = False,
) -> Client:
    """Return an existing client matching `name` (case-insensitive) or create a new one."""
    clean_name = (name or "").strip()[:200]
    if not clean_name:
        raise ValueError("Client name is required.")

    existing = db.execute(
        select(Client).where(func.lower(Client.name) == clean_name.lower())
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    now = utcnow()
    client = Client(
        name=clean_name,
        version=1,
        created_at=now,
        created_by=user.id if user else None,
        updated_at=now,
        updated_by=user.id if user else None,
    )
    db.add(client)
    db.flush()
    log_audit_event(
        db,
        user=user,
        entity_type="client",
        entity_id=client.id,
        action="create",
        summary=f"Created client '{client.name}'",
    )
    if auto_commit:
        db.commit()
        db.refresh(client)
    return client


def _resolve_editor_name(db: Session, user_id: int | None) -> str:
    if user_id:
        editor = db.get(User, user_id)
        if editor is not None:
            return editor.display_name
    return "another user"


def update_client(
    db: Session,
    *,
    client_id: int,
    expected_version: int,
    name: str,
    contact_person: str | None = "",
    email: str | None = "",
    phone: str | None = "",
    address: str | None = "",
    notes: str | None = "",
    user: User,
) -> Client:
    """Update a client record with atomic optimistic locking and field-level audit log."""
    client = db.get(Client, client_id)
    if client is None:
        raise LookupError("Client not found.")

    if client.version != expected_version:
        raise ClientLockError(
            current_client=client,
            updated_by_name=_resolve_editor_name(db, client.updated_by),
            updated_at=client.updated_at,
        )

    clean_name = (name or "").strip()[:200]
    if not clean_name:
        raise ValueError("Client name is required.")

    dup = db.execute(
        select(Client.id).where(
            func.lower(Client.name) == clean_name.lower(),
            Client.id != client_id,
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise ValueError(f"Another client named '{clean_name}' already exists.")

    claim = db.execute(
        update(Client)
        .where(Client.id == client_id, Client.version == expected_version)
        .values(version=expected_version + 1)
    )
    if claim.rowcount != 1:
        db.rollback()
        fresh = db.get(Client, client_id)
        assert fresh is not None
        raise ClientLockError(
            current_client=fresh,
            updated_by_name=_resolve_editor_name(db, fresh.updated_by),
            updated_at=fresh.updated_at,
        )

    new_vals: dict[str, Any] = {
        "name": clean_name,
        "contact_person": _clean_opt(contact_person, 160),
        "email": _clean_opt(email, 255),
        "phone": _clean_opt(phone, 80),
        "address": _clean_opt(address),
        "notes": _clean_opt(notes),
    }
    changes: dict[str, dict[str, Any]] = {}
    for k, nv in new_vals.items():
        ov = getattr(client, k)
        if ov != nv:
            changes[k] = {"old": ov, "new": nv}
            setattr(client, k, nv)

    now = utcnow()
    client.version = expected_version + 1
    client.updated_at = now
    client.updated_by = user.id

    log_audit_event(
        db,
        user=user,
        entity_type="client",
        entity_id=client.id,
        action="update",
        summary=f"Updated client '{client.name}'",
        changes=changes or None,
    )
    db.commit()
    db.refresh(client)
    return client


def delete_client(db: Session, *, client_id: int, user: User) -> None:
    """Delete a client while keeping all linked objects intact (`client_id` set to NULL)."""
    client = db.get(Client, client_id)
    if client is None:
        raise LookupError("Client not found.")

    linked_count = int(
        db.execute(
            select(func.count(CollectionObject.id)).where(CollectionObject.client_id == client_id)
        ).scalar_one()
    )
    name = client.name
    # Explicitly clear client_id so behavior is identical even if SQLite FK cascades aren't re-checked
    db.execute(
        update(CollectionObject)
        .where(CollectionObject.client_id == client_id)
        .values(client_id=None)
    )
    db.delete(client)
    log_audit_event(
        db,
        user=user,
        entity_type="client",
        entity_id=client_id,
        action="delete",
        summary=f"Deleted client '{name}' ({linked_count} object(s) unlinked)",
    )
    db.commit()


def assign_objects_to_client(
    db: Session,
    *,
    client_id: int,
    object_ids: list[int],
    user: User,
) -> int:
    """Link one or more existing objects to a client."""
    client = db.get(Client, client_id)
    if client is None:
        raise LookupError("Client not found.")
    clean_ids = sorted({int(oid) for oid in object_ids if oid})
    if not clean_ids:
        return 0

    now = utcnow()
    objs = list(
        db.execute(select(CollectionObject).where(CollectionObject.id.in_(clean_ids)))
        .scalars()
        .all()
    )
    assigned = 0
    for obj in objs:
        if obj.client_id == client.id:
            continue
        obj.client_id = client.id
        obj.version += 1
        obj.updated_at = now
        obj.updated_by = user.id
        assigned += 1

    if assigned:
        log_audit_event(
            db,
            user=user,
            entity_type="client",
            entity_id=client.id,
            action="update",
            summary=f"Linked {assigned} object(s) to client '{client.name}'",
        )
        db.commit()
    return assigned


def unassign_object_from_client(
    db: Session,
    *,
    client_id: int,
    object_id: int,
    user: User,
) -> None:
    """Unlink a single object from a client without deleting the object."""
    client = db.get(Client, client_id)
    if client is None:
        raise LookupError("Client not found.")
    obj = db.get(CollectionObject, object_id)
    if obj is None or obj.client_id != client_id:
        return
    obj.client_id = None
    obj.version += 1
    obj.updated_at = utcnow()
    obj.updated_by = user.id
    log_audit_event(
        db,
        user=user,
        entity_type="client",
        entity_id=client.id,
        action="update",
        summary=f"Unlinked {obj.accession_number} from client '{client.name}'",
    )
    db.commit()
