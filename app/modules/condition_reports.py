"""Optional Condition History module."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, exists, func, or_, select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models import CollectionObject, ConditionReport, ObjectDocument, User
from app.modules.base import ModuleDefinition


class ConditionReportsModule:
    """Optional Condition History module (default off; adds dated condition logs to the object Condition tab)."""

    definition = ModuleDefinition(
        key="condition_reports",
        label="Condition History",
        tab_label="",
        tab_href="",
        object_subtab_key="condition",
        object_subtab_label="Condition",
        list_type="condition_report",
        description="Log dated condition reports over time on each object's Condition tab.",
        default_enabled=False,
    )

    def list_assignable_targets(self, db: Session) -> list[dict[str, Any]]:
        return []

    def add_objects(self, db: Session, *, target_id: int, object_ids: list[int], user: User) -> tuple[str, int]:
        return "/condition-checks", 0

    def get_object_memberships(self, db: Session, object_id: int) -> list[dict[str, Any]]:
        return []

    def build_search_clause(self, like_pattern: str) -> Any:
        return exists(
            select(ConditionReport.id).where(
                ConditionReport.object_id == CollectionObject.id,
                or_(
                    ConditionReport.summary_notes.ilike(like_pattern, escape="\\"),
                    ConditionReport.recommended_actions.ilike(like_pattern, escape="\\"),
                    ConditionReport.examiner.ilike(like_pattern, escape="\\"),
                ),
            )
        )

    def get_data_summary(self, db: Session) -> dict[str, Any]:
        rep_count = int(db.execute(select(func.count(ConditionReport.id))).scalar_one())
        linked = int(
            db.execute(select(func.count(func.distinct(ConditionReport.object_id)))).scalar_one()
        )
        return {
            "records": rep_count,
            "linked_objects": linked,
            "active_loans": 0,
            "overdue_loans": 0,
            "active_warnings": 0,
            "status_line": f"{rep_count} condition report{'s' if rep_count != 1 else ''} across {linked} object{'s' if linked != 1 else ''}",
            "hide_message": f"{rep_count} condition report{'s' if rep_count != 1 else ''} will be hidden, not deleted.",
        }

    def erase_all_data(self, db: Session, config: AppConfig) -> dict[str, int]:
        summary = self.get_data_summary(db)
        db.execute(
            ObjectDocument.__table__.update()
            .where(ObjectDocument.condition_report_id.is_not(None))
            .values(condition_report_id=None)
        )
        db.execute(delete(ConditionReport))
        db.flush()
        return {
            "deleted_records": int(summary["records"]),
            "unlinked_objects": int(summary["linked_objects"]),
        }
