"""Collection export service: UTF-8 BOM CSV and XLSX export for full collection or filtered views."""

from __future__ import annotations

import csv
import io
import re
from typing import Any
from openpyxl import Workbook
from openpyxl.styles import Font
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    CollectionObject,
    CustomFieldValue,
    Exhibition,
    ExhibitionObject,
    ListItem,
    Loan,
    LoanObject,
    ObjectImage,
    ObjectList,
)
from app.services.object_service import (
    format_custom_field_value,
    list_custom_field_definitions,
    query_objects,
)


_PLAIN_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


def sanitize_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection while preserving plain negative/positive numbers."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    first = text[0]
    if first in ("=", "@", "\t", "\r"):
        return "'" + text
    if first in ("+", "-"):
        if _PLAIN_NUMBER_RE.fullmatch(text.strip()):
            return text
        return "'" + text
    stripped = text.lstrip(" ")
    if stripped and stripped[0] in ("=", "@"):
        return "'" + text
    return text


def _collect_export_dataset(
    db: Session,
    *,
    full_collection: bool = True,
    q: str = "",
    scope: str = "all",
    view: str = "all",
    enabled_modules: dict[str, bool] | None = None,
) -> tuple[list[str], list[list[str]]]:
    """Assemble export headers and row values covering core fields, custom fields, and memberships."""
    custom_defs = list_custom_field_definitions(db)

    if full_collection:
        stmt = (
            select(CollectionObject)
            .options(selectinload(CollectionObject.current_location))
            .order_by(CollectionObject.accession_number.asc())
        )
        objects = list(db.execute(stmt).scalars().all())
    else:
        res = query_objects(
            db,
            q=q,
            scope=scope,
            view=view,
            enabled_modules=enabled_modules,
            page=1,
            per_page=100_000,
        )
        # Re-fetch full list without 500-per-page cap if collection > 500
        if res.filtered_count > len(res.objects):
            all_objs: list[CollectionObject] = list(res.objects)
            for p in range(2, res.total_pages + 1):
                more = query_objects(
                    db,
                    q=q,
                    scope=scope,
                    view=view,
                    enabled_modules=enabled_modules,
                    page=p,
                    per_page=500,
                )
                all_objs.extend(more.objects)
            objects = all_objs
        else:
            objects = res.objects

    obj_ids = [o.id for o in objects]
    cf_map: dict[tuple[int, int], CustomFieldValue] = {}
    lists_by_obj: dict[int, list[str]] = {}
    exh_by_obj: dict[int, list[str]] = {}
    loans_by_obj: dict[int, list[str]] = {}
    primary_img_by_obj: dict[int, str] = {}

    if obj_ids:
        for cv in db.execute(select(CustomFieldValue).where(CustomFieldValue.object_id.in_(obj_ids))).scalars().all():
            cf_map[(cv.object_id, cv.field_id)] = cv

        for oid, lname in db.execute(
            select(ListItem.object_id, ObjectList.name)
            .join(ObjectList, ObjectList.id == ListItem.list_id)
            .where(ListItem.object_id.in_(obj_ids))
            .order_by(ObjectList.name.asc())
        ).all():
            lists_by_obj.setdefault(oid, []).append(lname)

        if full_collection or (enabled_modules or {}).get("exhibitions"):
            for oid, ename in db.execute(
                select(ExhibitionObject.object_id, Exhibition.name)
                .join(Exhibition, Exhibition.id == ExhibitionObject.exhibition_id)
                .where(ExhibitionObject.object_id.in_(obj_ids))
                .order_by(Exhibition.name.asc())
            ).all():
                exh_by_obj.setdefault(oid, []).append(ename)

        if full_collection or (enabled_modules or {}).get("loans"):
            for oid, lnum, cparty in db.execute(
                select(LoanObject.object_id, Loan.loan_number, Loan.counterparty_name)
                .join(Loan, Loan.id == LoanObject.loan_id)
                .where(LoanObject.object_id.in_(obj_ids))
                .order_by(Loan.loan_number.asc())
            ).all():
                loans_by_obj.setdefault(oid, []).append(f"{lnum} ({cparty})")

        for im in db.execute(
            select(ObjectImage)
            .where(ObjectImage.object_id.in_(obj_ids))
            .order_by(ObjectImage.is_primary.desc(), ObjectImage.sort_order.asc(), ObjectImage.id.asc())
        ).scalars().all():
            primary_img_by_obj.setdefault(im.object_id, im.original_filename)

    headers = [
        "Accession #",
        "Accession Date",
        "Title",
        "Object Type",
        "Maker / Culture",
        "Date",
        "Start Year",
        "End Year",
        "Materials",
        "Dimensions",
        "Condition",
        "Condition Notes",
        "Status",
        "Current Location",
        "Description",
        "Provenance",
        "Credit Line",
        "Keywords",
        "Notes",
    ]
    for defn in custom_defs:
        headers.append(defn.label)
    headers.extend(["Lists", "Exhibitions", "Loans", "Primary Image", "Created At", "Updated At"])

    rows: list[list[str]] = []
    for obj in objects:
        row = [
            obj.accession_number,
            obj.accession_date.isoformat() if obj.accession_date else "",
            obj.title,
            obj.object_type or "",
            obj.maker or "",
            obj.date_display or "",
            str(obj.date_start) if obj.date_start is not None else "",
            str(obj.date_end) if obj.date_end is not None else "",
            obj.medium or "",
            obj.dimensions or "",
            obj.condition or "",
            obj.condition_notes or "",
            obj.status or "",
            obj.current_location.full_path if obj.current_location else "",
            obj.description or "",
            obj.provenance or "",
            obj.credit_line or "",
            obj.keywords or "",
            obj.notes or "",
        ]
        for defn in custom_defs:
            row.append(format_custom_field_value(defn, cf_map.get((obj.id, defn.id))))
        row.extend(
            [
                "; ".join(lists_by_obj.get(obj.id, [])),
                "; ".join(exh_by_obj.get(obj.id, [])),
                "; ".join(loans_by_obj.get(obj.id, [])),
                primary_img_by_obj.get(obj.id, ""),
                obj.created_at.strftime("%Y-%m-%d %H:%M:%S UTC") if obj.created_at else "",
                obj.updated_at.strftime("%Y-%m-%d %H:%M:%S UTC") if obj.updated_at else "",
            ]
        )
        rows.append(row)

    return headers, rows


def export_collection_csv(
    db: Session,
    *,
    full_collection: bool = True,
    q: str = "",
    scope: str = "all",
    view: str = "all",
    enabled_modules: dict[str, bool] | None = None,
) -> bytes:
    """Generate a UTF-8 BOM CSV byte stream of the requested objects."""
    headers, rows = _collect_export_dataset(
        db,
        full_collection=full_collection,
        q=q,
        scope=scope,
        view=view,
        enabled_modules=enabled_modules,
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([sanitize_csv_cell(h) for h in headers])
    writer.writerows([[sanitize_csv_cell(cell) for cell in row] for row in rows])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def export_collection_xlsx(
    db: Session,
    *,
    full_collection: bool = True,
    q: str = "",
    scope: str = "all",
    view: str = "all",
    enabled_modules: dict[str, bool] | None = None,
) -> bytes:
    """Generate an Excel .xlsx workbook byte stream of the requested objects."""
    headers, rows = _collect_export_dataset(
        db,
        full_collection=full_collection,
        q=q,
        scope=scope,
        view=view,
        enabled_modules=enabled_modules,
    )
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Collection Objects"
    ws.append(headers)
    bold_font = Font(bold=True)
    for cell in ws[1]:
        cell.font = bold_font
    ws.freeze_panes = "A2"

    for row in rows:
        ws.append(row)
        # openpyxl treats any string beginning with "=" as a formula; force such values to plain text
        # so catalog data (e.g. a title like "=Untitled=") round-trips exactly and never executes.
        for cell in ws[ws.max_row]:
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.data_type = "s"

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
