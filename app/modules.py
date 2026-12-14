"""Unified internal module interface and registry for optional modules (Exhibitions, Loans)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

from sqlalchemy import String, delete, exists, func, or_, select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models import (
    Accession,
    CollectionObject,
    ConditionReport,
    Exhibition,
    ExhibitionObject,
    FeatureFlag,
    Loan,
    LoanDocument,
    LoanObject,
    User,
)
from app.services.audit_service import log_audit_event


@dataclass(frozen=True)
class ModuleDefinition:
    """Metadata describing an optional module behind one internal interface."""

    key: str
    label: str
    tab_label: str
    tab_href: str
    object_subtab_key: str
    object_subtab_label: str
    list_type: str
    description: str
    default_enabled: bool = False


class CollectionModule(Protocol):
    """Internal interface implemented by every optional module (Exhibitions, Loans, future modules)."""

    definition: ModuleDefinition

    def list_assignable_targets(self, db: Session) -> list[dict[str, Any]]:
        """Return existing records [{id, label, count}] that objects can be added to."""
        ...

    def add_objects(self, db: Session, *, target_id: int, object_ids: list[int], user: User) -> tuple[str, int]:
        """Assign objects to a module record and return (redirect_url, added_count)."""
        ...

    def get_object_memberships(self, db: Session, object_id: int) -> list[dict[str, Any]]:
        """Return memberships for an object page's chips and module sub-tab."""
        ...

    def build_search_clause(self, like_pattern: str) -> Any:
        """Return a SQLAlchemy boolean expression matching objects in this module."""
        ...

    def get_data_summary(self, db: Session) -> dict[str, Any]:
        """Return counts and status line used when confirming module hide/erase in Settings -> Features."""
        ...

    def erase_all_data(self, db: Session, config: AppConfig) -> dict[str, int]:
        """Permanently delete all records owned by this module without touching objects."""
        ...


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
                    func.lower(Exhibition.name).like(like_pattern),
                    func.lower(Exhibition.venue).like(like_pattern),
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
                    func.lower(Loan.loan_number).like(like_pattern),
                    func.lower(Loan.counterparty_name).like(like_pattern),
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
                    Accession.accession_number.ilike(like_pattern),
                    Accession.source_name.ilike(like_pattern),
                    Accession.credit_line.ilike(like_pattern),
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
                    ConditionReport.summary_notes.ilike(like_pattern),
                    ConditionReport.recommended_actions.ilike(like_pattern),
                    ConditionReport.examiner.ilike(like_pattern),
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
        db.execute(delete(ConditionReport))
        db.flush()
        return {
            "deleted_records": int(summary["records"]),
            "unlinked_objects": int(summary["linked_objects"]),
        }


class ModuleRegistry:
    """Single internal registry governing all optional collection modules."""

    def __init__(self, modules: list[CollectionModule]) -> None:
        self._modules: dict[str, CollectionModule] = {m.definition.key: m for m in modules}

    @property
    def modules(self) -> dict[str, CollectionModule]:
        return self._modules

    @property
    def definitions(self) -> dict[str, ModuleDefinition]:
        return {k: m.definition for k, m in self._modules.items()}

    def get(self, key: str) -> CollectionModule | None:
        return self._modules.get(key)

    def enabled_map(self, db: Session) -> dict[str, bool]:
        rows = db.execute(select(FeatureFlag)).scalars().all()
        flags = {row.module_key: row.enabled for row in rows}
        return {
            key: flags.get(key, mod.definition.default_enabled)
            for key, mod in self._modules.items()
        }

    def enabled_modules(self, db: Session) -> list[CollectionModule]:
        emap = self.enabled_map(db)
        return [mod for key, mod in self._modules.items() if emap.get(key, False)]

    def list_enabled_targets(self, db: Session) -> dict[str, list[dict[str, Any]]]:
        """Return {module_key: [targets]} for every currently enabled module."""
        return {
            mod.definition.key: mod.list_assignable_targets(db)
            for mod in self.enabled_modules(db)
        }


MODULE_REGISTRY = ModuleRegistry(
    [ExhibitionsModule(), LoansModule(), AccessionsModule(), ConditionReportsModule()]
)
OPTIONAL_MODULES: dict[str, ModuleDefinition] = MODULE_REGISTRY.definitions


def get_enabled_modules(db: Session) -> dict[str, bool]:
    """Return {module_key: bool} for all registered optional modules."""
    return MODULE_REGISTRY.enabled_map(db)


def is_module_enabled(db: Session, module_key: str) -> bool:
    """Check whether a specific optional module is currently enabled."""
    return MODULE_REGISTRY.enabled_map(db).get(module_key, False)
