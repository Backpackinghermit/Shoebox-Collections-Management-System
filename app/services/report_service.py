"""Extensible Report Export Framework: code-registered reports with streaming CSV and printable HTML."""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import CollectionObject, ObjectImage
from app.services.export_service import sanitize_csv_cell
from app.services.location_service import list_active_locations
from app.services.object_service import COMPLETED_STATUS, DEFAULT_STATUS_OPTIONS


@dataclass(frozen=True)
class ReportParam:
    """Parameter definition rendered automatically on the Reports page."""

    name: str
    label: str
    param_type: str = "text"  # "text" | "select" | "date"
    default: str = ""
    choices_fn: Callable[[Session], list[tuple[str, str]]] | None = None


@dataclass(frozen=True)
class ReportDefinition:
    """Registered report definition."""

    id: str
    title: str
    description: str
    params: list[ReportParam] = field(default_factory=list)
    run_fn: Callable[[Session, dict[str, str]], tuple[list[str], Iterator[list[Any]]]] = field(
        default=lambda _db, _p: ([], iter([]))
    )
    is_example: bool = False


REPORT_REGISTRY: dict[str, ReportDefinition] = {}


def register_report(defn: ReportDefinition) -> ReportDefinition:
    """Register a report definition by its unique id."""
    REPORT_REGISTRY[defn.id] = defn
    return defn


def list_registered_reports(db: Session) -> list[dict[str, Any]]:
    """Return report metadata with resolved select choices for template rendering."""
    out: list[dict[str, Any]] = []
    for defn in REPORT_REGISTRY.values():
        resolved_params = []
        for p in defn.params:
            choices = p.choices_fn(db) if p.choices_fn else []
            resolved_params.append(
                {
                    "name": p.name,
                    "label": p.label,
                    "param_type": p.param_type,
                    "default": p.default,
                    "choices": choices,
                }
            )
        out.append(
            {
                "id": defn.id,
                "title": defn.title,
                "description": defn.description,
                "is_example": defn.is_example,
                "params": resolved_params,
            }
        )
    return out


def stream_report_csv(headers: list[str], rows: Iterator[list[Any]]) -> Iterator[str]:
    """Yield CSV lines incrementally so large reports never buffer in memory."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([sanitize_csv_cell(h) for h in headers])
    yield buf.getvalue()
    buf.seek(0)
    buf.truncate(0)

    for row in rows:
        writer.writerow([sanitize_csv_cell(v) for v in row])
        yield buf.getvalue()
        buf.seek(0)
        buf.truncate(0)


# ---------------------------------------------------------------------------
# Built-in Example Report: Object List (can be removed or extended anytime)
# ---------------------------------------------------------------------------


def _location_choices(db: Session) -> list[tuple[str, str]]:
    return [("", "All locations")] + [(str(loc.id), loc.tree_label) for loc in list_active_locations(db)]


def _status_choices(_db: Session) -> list[tuple[str, str]]:
    return [("", "All active statuses")] + [(s, s) for s in DEFAULT_STATUS_OPTIONS]


def _run_object_list_report(
    db: Session, params: dict[str, str]
) -> tuple[list[str], Iterator[list[Any]]]:
    headers = ["Object / Job #", "Title", "Client", "Maker", "Time Period", "Status", "Condition", "Location"]
    stmt = (
        select(CollectionObject)
        .options(
            selectinload(CollectionObject.current_location),
            selectinload(CollectionObject.client),
        )
        .order_by(CollectionObject.accession_number.asc(), CollectionObject.id.asc())
    )
    loc_id = (params.get("location_id") or "").strip()
    if loc_id.isdigit():
        stmt = stmt.where(CollectionObject.current_location_id == int(loc_id))
    status_val = (params.get("status") or "").strip()
    if status_val:
        stmt = stmt.where(CollectionObject.status == status_val)
    else:
        stmt = stmt.where(CollectionObject.status != COMPLETED_STATUS)

    def _iter_rows() -> Iterator[list[Any]]:
        for obj in db.execute(stmt).scalars():
            yield [
                obj.accession_number,
                obj.title,
                obj.client.name if obj.client else "",
                obj.maker or "",
                obj.date_display or "",
                obj.status,
                obj.condition or "",
                obj.current_location.full_path if obj.current_location else "Unassigned",
            ]

    return headers, _iter_rows()


register_report(
    ReportDefinition(
        id="object_list",
        title="Object list",
        description="Example report: tabular inventory of collection objects, optionally filtered by location or status.",
        params=[
            ReportParam("location_id", "Location", param_type="select", choices_fn=_location_choices),
            ReportParam("status", "Status", param_type="select", choices_fn=_status_choices),
        ],
        run_fn=_run_object_list_report,
        is_example=True,
    )
)


def _run_missing_photos_report(
    db: Session, _params: dict[str, str]
) -> tuple[list[str], Iterator[list[Any]]]:
    headers = ["Accession #", "Title", "Status", "Location"]
    has_img_subq = select(ObjectImage.object_id).distinct()
    stmt = (
        select(CollectionObject)
        .options(selectinload(CollectionObject.current_location))
        .where(
            CollectionObject.status != COMPLETED_STATUS,
            CollectionObject.id.not_in(has_img_subq),
        )
        .order_by(CollectionObject.accession_number.asc())
    )

    def _iter_rows() -> Iterator[list[Any]]:
        for obj in db.execute(stmt).scalars():
            yield [
                obj.accession_number,
                obj.title,
                obj.status,
                obj.current_location.full_path if obj.current_location else "Unassigned",
            ]

    return headers, _iter_rows()


register_report(
    ReportDefinition(
        id="missing_photos",
        title="Objects missing photos",
        description="Active collection objects that do not yet have any uploaded images.",
        params=[],
        run_fn=_run_missing_photos_report,
    )
)
