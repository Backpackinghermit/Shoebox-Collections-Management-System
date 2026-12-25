"""Optional Loans (outgoing & incoming) module."""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models import CollectionObject, Loan, LoanDocument, LoanObject, User
from app.modules.base import ModuleDefinition
from app.services.audit_service import log_audit_event


class LoansModule:
    """Unified Loans (outgoing & incoming) module implementation."""

    definition = ModuleDefinition(
        key="loans",
        label="Loans",
        tab_label="Loans",
        tab_href="/loans",
        object_subtab_key="loans",
        object_subtab_label="Loans",
        list_type="loan",
        description="Track outgoing and incoming loans, due dates, and paperwork steps.",
        default_enabled=False,
    )

    def list_assignable_targets(self, db: Session) -> list[dict[str, Any]]:
        rows = db.execute(
            select(Loan, func.count(LoanObject.id))
            .outerjoin(LoanObject, LoanObject.loan_id == Loan.id)
            .group_by(Loan.id)
            .order_by(Loan.loan_number.desc())
        ).all()
        return [
            {
                "id": ln.id,
                "label": f"{ln.loan_number} — {ln.counterparty_name} ({ln.direction})",
                "count": int(cnt),
                "href": f"/loans/{ln.id}",
            }
            for ln, cnt in rows
        ]

    def add_objects(self, db: Session, *, target_id: int, object_ids: list[int], user: User) -> tuple[str, int]:
        loan = db.get(Loan, target_id)
        if loan is None:
            raise ValueError("Selected loan was not found.")

        existing_oids = set(
            db.execute(
                select(LoanObject.object_id).where(LoanObject.loan_id == loan.id)
            ).scalars().all()
        )
        added = 0
        for oid in sorted({int(x) for x in object_ids if x}):
            if oid in existing_oids or db.get(CollectionObject, oid) is None:
                continue
            db.add(LoanObject(loan_id=loan.id, object_id=oid))
            added += 1

        log_audit_event(
            db,
            user=user,
            entity_type="loan",
            entity_id=loan.id,
            action="update",
            summary=f"Added {added} object(s) to loan {loan.loan_number}",
        )
        db.commit()
        return f"/loans/{loan.id}", added

    def get_object_memberships(self, db: Session, object_id: int) -> list[dict[str, Any]]:
        rows = db.execute(
            select(Loan, LoanObject)
            .join(LoanObject, LoanObject.loan_id == Loan.id)
            .where(LoanObject.object_id == object_id)
            .order_by(Loan.start_date.desc(), Loan.loan_number.asc())
        ).all()
        return [
            {
                "id": ln.id,
                "chip_label": f"{ln.loan_number} ({ln.counterparty_name})",
                "href": f"/loans/{ln.id}",
                "loan_number": ln.loan_number,
                "direction": ln.direction,
                "counterparty_name": ln.counterparty_name,
                "start_date": ln.start_date,
                "end_date": ln.end_date,
                "status": ln.status,
                "notes": lo.notes,
            }
            for ln, lo in rows
        ]

    def build_search_clause(self, like_pattern: str) -> Any:
        return CollectionObject.id.in_(
            select(LoanObject.object_id)
            .join(Loan, Loan.id == LoanObject.loan_id)
            .where(
                or_(
                    func.lower(Loan.loan_number).like(like_pattern, escape="\\"),
                    func.lower(Loan.counterparty_name).like(like_pattern, escape="\\"),
                )
            )
        )

    def get_data_summary(self, db: Session) -> dict[str, Any]:
        today = date.today()
        record_count = int(db.execute(select(func.count(Loan.id))).scalar_one())
        object_links = int(db.execute(select(func.count(func.distinct(LoanObject.object_id)))).scalar_one())
        overdue_cond = or_(
            Loan.status == "overdue",
            (Loan.status != "returned") & (Loan.end_date.is_not(None)) & (Loan.end_date < today),
        )
        overdue_count = int(db.execute(select(func.count(Loan.id)).where(overdue_cond)).scalar_one())
        active_or_overdue = int(
            db.execute(
                select(func.count(Loan.id)).where(
                    or_(
                        Loan.status.in_(("active", "overdue")),
                        overdue_cond,
                    )
                )
            ).scalar_one()
        )
        returned_count = int(
            db.execute(select(func.count(Loan.id)).where(Loan.status == "returned")).scalar_one()
        )
        if record_count == 0:
            status_line = "No loans yet"
        else:
            parts: list[str] = []
            if active_or_overdue:
                loan_word = "active loan" if active_or_overdue == 1 else "active loans"
                if overdue_count:
                    parts.append(f"{active_or_overdue} {loan_word} ({overdue_count} overdue)")
                else:
                    parts.append(f"{active_or_overdue} {loan_word}")
            pending = record_count - active_or_overdue - returned_count
            if pending > 0:
                parts.append(f"{pending} pending")
            if returned_count or not parts:
                parts.append(f"{returned_count} returned")
            status_line = ", ".join(parts)
        return {
            "records": record_count,
            "linked_objects": object_links,
            "active_warnings": active_or_overdue,
            "overdue_count": overdue_count,
            "returned_count": returned_count,
            "status_line": status_line,
        }

    def erase_all_data(self, db: Session, config: AppConfig) -> dict[str, int]:
        summary = self.get_data_summary(db)
        disk_files = [
            config.media_dir / doc.file_path
            for doc in db.execute(select(LoanDocument)).scalars().all()
        ]
        db.execute(delete(LoanDocument))
        db.execute(delete(LoanObject))
        db.execute(delete(Loan))
        db.flush()
        for fpath in disk_files:
            try:
                if fpath.is_file():
                    fpath.unlink()
            except OSError:
                pass
        return {
            "deleted_records": int(summary["records"]),
            "unlinked_objects": int(summary["linked_objects"]),
        }
