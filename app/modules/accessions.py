"""Optional Accession Lots module."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, exists, func, or_, select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models import Accession, CollectionObject, User
from app.modules.base import ModuleDefinition
from app.services.audit_service import log_audit_event


class AccessionsModule:
    """Optional Accession Lots module (default off)."""

    definition = ModuleDefinition(
        key="accessions",
        label="Accession Lots",
        tab_label="Accessions",
        tab_href="/accessions",
        object_subtab_key="overview",
        object_subtab_label="Accession Lot",
        list_type="accession",
        description="Group acquired objects into formal accession lots with donor/source, acquisition method, and restrictions.",
        default_enabled=False,
    )

    def list_assignable_targets(self, db: Session) -> list[dict[str, Any]]:
        rows = db.execute(
            select(Accession, func.count(CollectionObject.id))
            .outerjoin(CollectionObject, CollectionObject.accession_id == Accession.id)
            .group_by(Accession.id)
            .order_by(Accession.accession_number.desc())
        ).all()
        return [
            {
                "id": acc.id,
                "label": f"{acc.accession_number}" + (f" ({acc.source_name})" if acc.source_name else ""),
                "count": int(cnt),
                "href": f"/accessions?id={acc.id}",
            }
            for acc, cnt in rows
        ]

    def add_objects(self, db: Session, *, target_id: int, object_ids: list[int], user: User) -> tuple[str, int]:
        acc = db.get(Accession, target_id)
        if acc is None:
            raise ValueError("Selected accession lot was not found.")
        added = 0
        for oid in sorted({int(x) for x in object_ids if x}):
            obj = db.get(CollectionObject, oid)
            if obj is not None and obj.accession_id != acc.id:
                obj.accession_id = acc.id
                added += 1
        if added:
            log_audit_event(
                db,
                user=user,
                entity_type="accession",
                entity_id=acc.id,
                action="update",
                summary=f"Assigned {added} object(s) to accession lot '{acc.accession_number}'",
            )
        db.commit()
        return f"/accessions?id={acc.id}", added

    def get_object_memberships(self, db: Session, object_id: int) -> list[dict[str, Any]]:
        obj = db.get(CollectionObject, object_id)
        if obj is None or obj.accession_id is None:
            return []
        acc = db.get(Accession, obj.accession_id)
        if acc is None:
            return []
        return [
            {
                "id": acc.id,
                "name": acc.accession_number,
                "href": f"/accessions?id={acc.id}",
                "chip_label": f"Lot: {acc.accession_number}",
            }
        ]

    def build_search_clause(self, like_pattern: str) -> Any:
        return exists(
            select(Accession.id).where(
                Accession.id == CollectionObject.accession_id,
                or_(
                    Accession.accession_number.ilike(like_pattern, escape="\\"),
                    Accession.source_name.ilike(like_pattern, escape="\\"),
                    Accession.credit_line.ilike(like_pattern, escape="\\"),
                ),
            )
        )

    def get_data_summary(self, db: Session) -> dict[str, Any]:
        acc_count = int(db.execute(select(func.count(Accession.id))).scalar_one())
        linked = int(
            db.execute(
                select(func.count(CollectionObject.id)).where(CollectionObject.accession_id.is_not(None))
            ).scalar_one()
        )
        return {
            "records": acc_count,
            "linked_objects": linked,
            "active_loans": 0,
            "overdue_loans": 0,
            "active_warnings": 0,
            "status_line": f"{acc_count} accession lot{'s' if acc_count != 1 else ''}, {linked} linked object{'s' if linked != 1 else ''}",
            "hide_message": f"{acc_count} accession lot{'s' if acc_count != 1 else ''} and {linked} object link{'s' if linked != 1 else ''} will be hidden, not deleted.",
        }

    def erase_all_data(self, db: Session, config: AppConfig) -> dict[str, int]:
        summary = self.get_data_summary(db)
        db.execute(
            CollectionObject.__table__.update()
            .where(CollectionObject.accession_id.is_not(None))
            .values(accession_id=None)
        )
        db.execute(delete(Accession))
        db.flush()
        return {
            "deleted_records": int(summary["records"]),
            "unlinked_objects": int(summary["linked_objects"]),
        }
