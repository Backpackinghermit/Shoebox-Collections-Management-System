"""Optional Exhibitions module."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models import CollectionObject, Exhibition, ExhibitionObject, User
from app.modules.base import ModuleDefinition
from app.services.audit_service import log_audit_event


class ExhibitionsModule:
    """Exhibitions module implementation."""

    definition = ModuleDefinition(
        key="exhibitions",
        label="Exhibitions",
        tab_label="Exhibitions",
        tab_href="/exhibitions",
        object_subtab_key="exhibitions",
        object_subtab_label="Exhibitions",
        list_type="exhibition",
        description="Plan exhibitions, track which objects are in each, and print checklists.",
        default_enabled=True,
    )

    def list_assignable_targets(self, db: Session) -> list[dict[str, Any]]:
        rows = db.execute(
            select(Exhibition, func.count(ExhibitionObject.id))
            .outerjoin(ExhibitionObject, ExhibitionObject.exhibition_id == Exhibition.id)
            .group_by(Exhibition.id)
            .order_by(Exhibition.name.asc())
        ).all()
        return [
            {
                "id": exh.id,
                "label": exh.name,
                "count": int(cnt),
                "href": f"/exhibitions?id={exh.id}",
            }
            for exh, cnt in rows
        ]

    def add_objects(self, db: Session, *, target_id: int, object_ids: list[int], user: User) -> tuple[str, int]:
        exh = db.get(Exhibition, target_id)
        if exh is None:
            raise ValueError("Selected exhibition was not found.")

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
        for oid in sorted({int(x) for x in object_ids if x}):
            if oid in existing_oids or db.get(CollectionObject, oid) is None:
                continue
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

        log_audit_event(
            db,
            user=user,
            entity_type="exhibition",
            entity_id=exh.id,
            action="update",
            summary=f"Added {added} object(s) to exhibition '{exh.name}'",
        )
        db.commit()
        return f"/exhibitions?id={exh.id}", added

    def get_object_memberships(self, db: Session, object_id: int) -> list[dict[str, Any]]:
        rows = db.execute(
            select(Exhibition, ExhibitionObject)
            .join(ExhibitionObject, ExhibitionObject.exhibition_id == Exhibition.id)
            .where(ExhibitionObject.object_id == object_id)
            .order_by(Exhibition.opens_on.desc(), Exhibition.name.asc())
        ).all()
        return [
            {
                "id": exh.id,
                "chip_label": exh.name,
                "href": f"/exhibitions?id={exh.id}",
                "name": exh.name,
                "venue": exh.venue,
                "opens_on": exh.opens_on,
                "closes_on": exh.closes_on,
                "status": exh.status,
                "case_position": eo.case_position,
                "mount_type": eo.mount_type,
                "prep_status": eo.prep_status,
            }
            for exh, eo in rows
        ]

    def build_search_clause(self, like_pattern: str) -> Any:
        return CollectionObject.id.in_(
            select(ExhibitionObject.object_id)
            .join(Exhibition, Exhibition.id == ExhibitionObject.exhibition_id)
            .where(
                or_(
                    func.lower(Exhibition.name).like(like_pattern, escape="\\"),
                    func.lower(Exhibition.venue).like(like_pattern, escape="\\"),
                )
            )
        )

    def get_data_summary(self, db: Session) -> dict[str, Any]:
        record_count = int(db.execute(select(func.count(Exhibition.id))).scalar_one())
        object_links = int(db.execute(select(func.count(func.distinct(ExhibitionObject.object_id)))).scalar_one())
        if record_count == 0:
            status_line = "No exhibitions yet"
        else:
            exh_word = "exhibition" if record_count == 1 else "exhibitions"
            obj_word = "object" if object_links == 1 else "objects"
            status_line = f"{record_count} {exh_word}, {object_links} {obj_word}"
        return {
            "records": record_count,
            "linked_objects": object_links,
            "active_warnings": 0,
            "overdue_count": 0,
            "returned_count": 0,
            "status_line": status_line,
        }

    def erase_all_data(self, db: Session, config: AppConfig) -> dict[str, int]:
        summary = self.get_data_summary(db)
        db.execute(delete(ExhibitionObject))
        db.execute(delete(Exhibition))
        db.flush()
        return {
            "deleted_records": int(summary["records"]),
            "unlinked_objects": int(summary["linked_objects"]),
        }
