"""Optional Accession Lots module router (/accessions)."""

from __future__ import annotations

from datetime import date
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.models import Accession, CollectionObject, User
from app.modules import get_enabled_modules, is_module_enabled
from app.security import get_db, require_editor, require_user
from app.services.audit_service import log_audit_event
from app.services.search_service import escape_like
from app.services.object_service import DEFAULT_STATUS_OPTIONS, create_object
from app.services.setup_service import get_setting, is_setup_completed

router = APIRouter()

ACQUISITION_METHODS = [
    "Gift",
    "Purchase",
    "Bequest",
    "Transfer",
    "Exchange",
    "Field collection",
    "Found in collection",
    "Unknown",
]


def _parse_date(raw: str | None) -> date | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"Invalid date '{s}'. Use YYYY-MM-DD.") from exc


def _suggest_next_lot_number(db: Session) -> str:
    year = date.today().year
    prefix = f"{year}."
    existing = list(
        db.execute(
            select(Accession.accession_number).where(Accession.accession_number.like(f"{prefix}%"))
        )
        .scalars()
        .all()
    )
    max_n = 0
    for acc_num in existing:
        rest = acc_num[len(prefix) :].split(".")[0]
        if rest.isdigit():
            max_n = max(max_n, int(rest))
    return f"{year}.{max_n + 1}"


def _suggest_next_item_number(db: Session, lot: Accession) -> str:
    prefix = f"{lot.accession_number}."
    existing = list(
        db.execute(
            select(CollectionObject.accession_number).where(
                CollectionObject.accession_number.like(f"{prefix}%")
            )
        )
        .scalars()
        .all()
    )
    max_n = 0
    for num in existing:
        rest = num[len(prefix) :].split(".")[0]
        if rest.isdigit():
            max_n = max(max_n, int(rest))
    return f"{lot.accession_number}.{max_n + 1}"


def _search_picker_objects(db: Session, *, accession_id: int | None, q: str = "", limit: int = 30) -> list[CollectionObject]:
    stmt = select(CollectionObject).where(CollectionObject.status != "Deaccessioned")
    if accession_id is not None:
        stmt = stmt.where(
            or_(CollectionObject.accession_id.is_(None), CollectionObject.accession_id != accession_id)
        )
    clean_q = (q or "").strip()
    if clean_q:
        like = f"%{escape_like(clean_q)}%"
        stmt = stmt.where(
            or_(
                CollectionObject.accession_number.ilike(like, escape="\\"),
                CollectionObject.title.ilike(like, escape="\\"),
                CollectionObject.maker.ilike(like, escape="\\"),
            )
        )
    stmt = stmt.order_by(CollectionObject.accession_number.asc()).limit(limit)
    return list(db.execute(stmt).scalars().all())


@router.get("/accessions/picker", response_class=HTMLResponse)
def accession_picker_results(
    request: Request,
    accession_id: int | None = None,
    q: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "accessions"):
        raise HTTPException(status_code=404, detail="Accession Lots module is currently disabled.")
    return request.app.state.templates.TemplateResponse(
        request,
        "exhibitions/_picker_results.html",
        {"picker_objects": _search_picker_objects(db, accession_id=accession_id, q=q)},
    )


@router.get("/accessions", response_class=HTMLResponse)
def accessions_page(
    request: Request,
    id: int | None = None,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    if not is_module_enabled(db, "accessions"):
        raise HTTPException(status_code=404, detail="Accession Lots module is currently disabled.")

    rows = db.execute(
        select(Accession, func.count(CollectionObject.id))
        .outerjoin(CollectionObject, CollectionObject.accession_id == Accession.id)
        .group_by(Accession.id)
        .order_by(Accession.date_accessioned.desc(), Accession.accession_number.desc())
    ).all()
    sidebar_items = [{"accession": acc, "count": int(cnt)} for acc, cnt in rows]

    selected: Accession | None = None
    if id is not None:
        selected = db.execute(
            select(Accession)
            .options(selectinload(Accession.objects))
            .where(Accession.id == id)
        ).scalar_one_or_none()
    elif sidebar_items:
        first_id = sidebar_items[0]["accession"].id
        selected = db.execute(
            select(Accession)
            .options(selectinload(Accession.objects))
            .where(Accession.id == first_id)
        ).scalar_one_or_none()

    picker_objects = (
        _search_picker_objects(db, accession_id=selected.id) if selected is not None else []
    )
    suggested_item_number = _suggest_next_item_number(db, selected) if selected is not None else ""

    return request.app.state.templates.TemplateResponse(
        request,
        "accessions/index.html",
        {
            "current_user": current_user,
            "institution_name": get_setting(db, "institution_name", "Collections"),
            "enabled_modules": get_enabled_modules(db),
            "active_tab": "accessions",
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
            "sidebar_items": sidebar_items,
            "selected": selected,
            "picker_objects": picker_objects,
            "suggested_item_number": suggested_item_number,
            "status_options": DEFAULT_STATUS_OPTIONS,
            "acquisition_methods": ACQUISITION_METHODS,
            "suggested_lot_number": _suggest_next_lot_number(db),
            "flash_message": msg,
            "error_message": err or None,
        },
    )


@router.post("/accessions/new")
def create_accession_route(
    accession_number: str = Form(...),
    date_accessioned: str = Form(""),
    source_name: str = Form(""),
    acquisition_method: str = Form("Gift"),
    transfer_documented: str | None = Form(None),
    credit_line: str = Form(""),
    restrictions: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_module_enabled(db, "accessions"):
        raise HTTPException(status_code=404, detail="Accession Lots module is currently disabled.")
    clean_num = accession_number.strip()[:100]
    if not clean_num:
        return RedirectResponse(url="/accessions?err=Accession+lot+number+is+required.", status_code=303)
    exists = db.execute(
        select(Accession.id).where(func.lower(Accession.accession_number) == clean_num.lower())
    ).scalar_one_or_none()
    if exists is not None:
        return RedirectResponse(
            url=f"/accessions?{urlencode({'err': f'Accession lot {clean_num} already exists.'})}",
            status_code=303,
        )
    try:
        dt = _parse_date(date_accessioned)
    except ValueError as exc:
        return RedirectResponse(url=f"/accessions?{urlencode({'err': str(exc)})}", status_code=303)

    acc = Accession(
        accession_number=clean_num,
        date_accessioned=dt,
        source_name=source_name.strip()[:255] or None,
        acquisition_method=acquisition_method.strip()[:80] or None,
        transfer_documented=(transfer_documented == "true"),
        credit_line=credit_line.strip()[:255] or None,
        restrictions=restrictions.strip() or None,
        notes=notes.strip() or None,
        created_by=current_user.id,
        updated_by=current_user.id,
    )
    db.add(acc)
    db.flush()
    log_audit_event(
        db,
        user=current_user,
        entity_type="accession",
        entity_id=acc.id,
        action="create",
        summary=f"Created accession lot '{acc.accession_number}'",
    )
    db.commit()
    return RedirectResponse(url=f"/accessions?id={acc.id}&msg=Accession+lot+created.", status_code=303)


def _require_accessions_enabled(db: Session) -> None:
    if not is_module_enabled(db, "accessions"):
        raise HTTPException(
            status_code=404, detail="Accession Lots module is currently disabled."
        )


@router.post("/accessions/{accession_id}/objects/add")
async def add_objects_to_accession_route(
    accession_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    _require_accessions_enabled(db)
    acc = db.get(Accession, accession_id)
    if acc is None:
        raise HTTPException(status_code=404, detail="Accession lot not found.")

    form = await request.form()
    target_ids: set[int] = set()
    for raw_id in form.getlist("object_ids"):
        s = str(raw_id).strip()
        if s.isdigit():
            target_ids.add(int(s))

    raw_acc_nums = str(form.get("accession_numbers") or "")
    for token in raw_acc_nums.replace("\n", ",").split(","):
        clean = token.strip()
        if not clean:
            continue
        found = db.execute(
            select(CollectionObject.id).where(func.lower(CollectionObject.accession_number) == clean.lower())
        ).scalar_one_or_none()
        if found is not None:
            target_ids.add(int(found))

    added = 0
    for oid in sorted(target_ids):
        obj = db.get(CollectionObject, oid)
        if obj is not None and obj.accession_id != acc.id:
            obj.accession_id = acc.id
            added += 1

    if added:
        log_audit_event(
            db,
            user=current_user,
            entity_type="accession",
            entity_id=acc.id,
            action="update",
            summary=f"Linked {added} object(s) to accession lot '{acc.accession_number}'",
        )
        db.commit()
    return RedirectResponse(
        url=f"/accessions?id={acc.id}&{urlencode({'msg': f'Added {added} object(s) to lot.'})}",
        status_code=303,
    )


@router.post("/accessions/{accession_id}/objects/new")
def create_object_in_accession_route(
    accession_id: int,
    accession_number: str = Form(...),
    title: str = Form(...),
    object_type: str = Form(""),
    maker: str = Form(""),
    status: str = Form("In storage"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    _require_accessions_enabled(db)
    acc = db.get(Accession, accession_id)
    if acc is None:
        raise HTTPException(status_code=404, detail="Accession lot not found.")
    try:
        obj = create_object(
            db,
            data={
                "accession_number": accession_number,
                "accession_date": acc.date_accessioned.isoformat() if acc.date_accessioned else "",
                "title": title,
                "object_type": object_type,
                "maker": maker,
                "credit_line": acc.credit_line or "",
                "status": status,
            },
            custom_inputs={},
            user=current_user,
        )
        obj.accession_id = acc.id
        db.commit()
    except ValueError as exc:
        return RedirectResponse(
            url=f"/accessions?id={acc.id}&{urlencode({'err': str(exc)})}",
            status_code=303,
        )
    return RedirectResponse(
        url=f"/accessions?id={acc.id}&msg=Created+and+linked+new+object.",
        status_code=303,
    )


@router.post("/accessions/{accession_id}/add-object")
def add_object_to_accession_route(
    accession_id: int,
    object_id: int = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    _require_accessions_enabled(db)
    acc = db.get(Accession, accession_id)
    obj = db.get(CollectionObject, object_id)
    if acc is None or obj is None:
        raise HTTPException(status_code=404, detail="Accession lot or object not found.")
    obj.accession_id = acc.id
    log_audit_event(
        db,
        user=current_user,
        entity_type="accession",
        entity_id=acc.id,
        action="update",
        summary=f"Linked {obj.accession_number} to accession lot '{acc.accession_number}'",
    )
    db.commit()
    return RedirectResponse(url=f"/accessions?id={acc.id}&msg=Object+added+to+lot.", status_code=303)


@router.post("/accessions/{accession_id}/remove-object/{object_id}")
def remove_object_from_accession_route(
    accession_id: int,
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    _require_accessions_enabled(db)
    obj = db.get(CollectionObject, object_id)
    if obj is not None and obj.accession_id == accession_id:
        obj.accession_id = None
        db.commit()
    return RedirectResponse(url=f"/accessions?id={accession_id}&msg=Object+removed+from+lot.", status_code=303)


@router.post("/accessions/{accession_id}/delete")
def delete_accession_route(
    accession_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    _require_accessions_enabled(db)
    acc = db.get(Accession, accession_id)
    if acc is not None:
        num = acc.accession_number
        db.delete(acc)
        log_audit_event(
            db,
            user=current_user,
            entity_type="accession",
            entity_id=accession_id,
            action="delete",
            summary=f"Deleted accession lot '{num}'",
        )
        db.commit()
    return RedirectResponse(url="/accessions?msg=Accession+lot+deleted.", status_code=303)
