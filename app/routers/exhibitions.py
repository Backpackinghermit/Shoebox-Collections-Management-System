"""Exhibitions module router (gated by MODULE_REGISTRY / feature_flags)."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.models import Exhibition, User
from app.modules import get_enabled_modules, is_module_enabled
from app.security import get_db, require_editor, require_user
from app.services.exhibition_service import (
    ExhibitionLockError,
    add_objects_to_exhibition,
    create_exhibition,
    delete_exhibition,
    get_exhibition_checklist,
    list_exhibitions_for_sidebar,
    move_exhibition_item_step,
    remove_exhibition_item,
    reorder_exhibition_items,
    update_exhibition,
    update_exhibition_item,
)
from app.services.object_service import resolve_start_with_object_ids, search_objects_for_picker
from app.services.setup_service import get_setting, is_setup_completed

router = APIRouter()

EXHIBITION_MESSAGES = {
    "created": "Exhibition created.",
    "saved": "Exhibition details updated.",
    "deleted": "Exhibition deleted.",
    "objects_added": "Added objects to exhibition.",
    "item_saved": "Checklist row saved.",
    "reordered": "Checklist order updated.",
    "item_removed": "Removed object from exhibition.",
}


def _render_exhibitions_page(
    request: Request,
    db: Session,
    *,
    current_user: User,
    selected_id: int | None = None,
    flash_message: str = "",
    error_message: str | None = None,
    conflict_error: str | None = None,
    draft_details: dict[str, Any] | None = None,
    open_details_modal: bool = False,
    status_code: int = 200,
) -> HTMLResponse:
    active_planned, past = list_exhibitions_for_sidebar(db)
    all_pairs = active_planned + past

    target_id = selected_id
    if target_id is None and all_pairs:
        target_id = all_pairs[0][0].id

    active_exhibition: Exhibition | None = None
    checklist_items: list[dict[str, Any]] = []
    if target_id is not None:
        active_exhibition, checklist_items = get_exhibition_checklist(db, target_id)
        if active_exhibition is None and all_pairs:
            active_exhibition, checklist_items = get_exhibition_checklist(db, all_pairs[0][0].id)

    picker_objects = search_objects_for_picker(db, q="", limit=30) if active_exhibition else []
    existing_oids = {entry["obj"].id for entry in checklist_items}

    return request.app.state.templates.TemplateResponse(
        request,
        "exhibitions/index.html",
        {
            "current_user": current_user,
            "institution_name": get_setting(db, "institution_name", "Collections"),
            "enabled_modules": get_enabled_modules(db),
            "active_tab": "exhibitions",
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
            "active_planned": active_planned,
            "past_exhibitions": past,
            "active_exhibition": active_exhibition,
            "checklist_items": checklist_items,
            "picker_objects": picker_objects,
            "existing_oids": existing_oids,
            "flash_message": flash_message,
            "error_message": error_message,
            "conflict_error": conflict_error,
            "draft_details": draft_details,
            "open_details_modal": open_details_modal,
        },
        status_code=status_code,
    )


@router.get("/exhibitions", response_class=HTMLResponse)
def exhibitions_index_page(
    request: Request,
    id: int | None = None,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    if not is_module_enabled(db, "exhibitions"):
        return RedirectResponse(url="/", status_code=303)

    return _render_exhibitions_page(
        request,
        db,
        current_user=current_user,
        selected_id=id,
        flash_message=EXHIBITION_MESSAGES.get(msg, ""),
        error_message=err or None,
    )


@router.get("/exhibitions/picker", response_class=HTMLResponse)
def exhibitions_object_picker_partial(
    request: Request,
    q: str = "",
    exhibition_id: int | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "exhibitions"):
        return HTMLResponse("", status_code=403)
    existing_oids: set[int] = set()
    if exhibition_id:
        _, items = get_exhibition_checklist(db, exhibition_id)
        existing_oids = {entry["obj"].id for entry in items}
    objs = search_objects_for_picker(db, q=q, limit=40)
    return request.app.state.templates.TemplateResponse(
        request,
        "exhibitions/_picker_results.html",
        {"picker_objects": objs, "existing_oids": existing_oids},
    )


@router.post("/exhibitions/new")
def create_exhibition_route(
    name: str = Form(...),
    venue: str = Form(""),
    curator: str = Form(""),
    opens_on: str = Form(""),
    closes_on: str = Form(""),
    status: str = Form("planned"),
    notes: str = Form(""),
    start_with: str = Form("empty"),
    selected_ids: str = Form(""),
    search_q: str = Form(""),
    search_scope: str = Form("all"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_module_enabled(db, "exhibitions"):
        return RedirectResponse(url="/", status_code=303)

    initial_ids = resolve_start_with_object_ids(
        db,
        start_with=start_with,
        selected_ids_raw=selected_ids,
        search_q=search_q,
        search_scope=search_scope,
        enabled_modules=get_enabled_modules(db),
    )
    try:
        exh = create_exhibition(
            db,
            name=name,
            venue=venue,
            curator=curator,
            opens_on_raw=opens_on,
            closes_on_raw=closes_on,
            status=status,
            notes=notes,
            initial_object_ids=initial_ids,
            user=current_user,
        )
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/exhibitions?{qs}", status_code=303)

    return RedirectResponse(url=f"/exhibitions?id={exh.id}&msg=created", status_code=303)


@router.post("/exhibitions/{exhibition_id}/edit", response_class=HTMLResponse)
def update_exhibition_route(
    request: Request,
    exhibition_id: int,
    version: int = Form(...),
    name: str = Form(...),
    venue: str = Form(""),
    curator: str = Form(""),
    opens_on: str = Form(""),
    closes_on: str = Form(""),
    status: str = Form("planned"),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_module_enabled(db, "exhibitions"):
        return RedirectResponse(url="/", status_code=303)

    draft = {
        "name": name,
        "venue": venue,
        "curator": curator,
        "opens_on": opens_on,
        "closes_on": closes_on,
        "status": status,
        "notes": notes,
    }
    try:
        update_exhibition(
            db,
            exhibition_id=exhibition_id,
            expected_version=version,
            name=name,
            venue=venue,
            curator=curator,
            opens_on_raw=opens_on,
            closes_on_raw=closes_on,
            status=status,
            notes=notes,
            user=current_user,
        )
        return RedirectResponse(url=f"/exhibitions?id={exhibition_id}&msg=saved", status_code=303)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Exhibition not found.") from exc
    except ExhibitionLockError as exc:
        return _render_exhibitions_page(
            request,
            db,
            current_user=current_user,
            selected_id=exhibition_id,
            conflict_error=exc.message,
            draft_details=draft,
            open_details_modal=True,
            status_code=409,
        )
    except ValueError as exc:
        return _render_exhibitions_page(
            request,
            db,
            current_user=current_user,
            selected_id=exhibition_id,
            error_message=str(exc),
            draft_details=draft,
            open_details_modal=True,
            status_code=400,
        )


@router.post("/exhibitions/{exhibition_id}/delete")
def delete_exhibition_route(
    exhibition_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_module_enabled(db, "exhibitions"):
        return RedirectResponse(url="/", status_code=303)
    try:
        delete_exhibition(db, exhibition_id=exhibition_id, user=current_user)
    except LookupError:
        pass
    return RedirectResponse(url="/exhibitions?msg=deleted", status_code=303)


@router.post("/exhibitions/{exhibition_id}/objects/add")
async def add_objects_to_exhibition_route(
    request: Request,
    exhibition_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_module_enabled(db, "exhibitions"):
        return RedirectResponse(url="/", status_code=303)
    form = await request.form()
    selected = [int(str(v)) for v in form.getlist("object_ids") if str(v).isdigit()]
    acc_raw = str(form.get("accession_numbers") or "")
    try:
        add_objects_to_exhibition(
            db,
            exhibition_id=exhibition_id,
            object_ids=selected,
            accession_numbers_raw=acc_raw,
            user=current_user,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Exhibition not found.") from exc
    return RedirectResponse(url=f"/exhibitions?id={exhibition_id}&msg=objects_added", status_code=303)


@router.post("/exhibitions/{exhibition_id}/items/{item_id}/update")
def update_exhibition_item_route(
    request: Request,
    exhibition_id: int,
    item_id: int,
    case_position: str = Form(""),
    mount_type: str = Form(""),
    prep_status: str = Form("not_started"),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_module_enabled(db, "exhibitions"):
        return RedirectResponse(url="/", status_code=303)
    try:
        update_exhibition_item(
            db,
            exhibition_id=exhibition_id,
            item_id=item_id,
            case_position=case_position,
            mount_type=mount_type,
            prep_status=prep_status,
            notes=notes,
            user=current_user,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Checklist item not found.") from exc

    if request.headers.get("HX-Request") == "true":
        return HTMLResponse('<span style="font-size:12px;color:var(--accent);">Saved</span>')
    return RedirectResponse(url=f"/exhibitions?id={exhibition_id}&msg=item_saved", status_code=303)


@router.post("/exhibitions/{exhibition_id}/items/{item_id}/move")
def move_exhibition_item_route(
    exhibition_id: int,
    item_id: int,
    direction: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_module_enabled(db, "exhibitions"):
        return RedirectResponse(url="/", status_code=303)
    move_exhibition_item_step(
        db,
        exhibition_id=exhibition_id,
        item_id=item_id,
        direction=direction,
        user=current_user,
    )
    return RedirectResponse(url=f"/exhibitions?id={exhibition_id}&msg=reordered", status_code=303)


@router.post("/exhibitions/{exhibition_id}/reorder")
def reorder_exhibition_items_route(
    request: Request,
    exhibition_id: int,
    ordered_ids: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_module_enabled(db, "exhibitions"):
        return RedirectResponse(url="/", status_code=303)
    parsed = [int(tok.strip()) for tok in ordered_ids.split(",") if tok.strip().isdigit()]
    reorder_exhibition_items(db, exhibition_id=exhibition_id, ordered_item_ids=parsed, user=current_user)
    if request.headers.get("HX-Request") == "true":
        return HTMLResponse("", status_code=204)
    return RedirectResponse(url=f"/exhibitions?id={exhibition_id}&msg=reordered", status_code=303)


@router.post("/exhibitions/{exhibition_id}/items/{item_id}/remove")
def remove_exhibition_item_route(
    exhibition_id: int,
    item_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_module_enabled(db, "exhibitions"):
        return RedirectResponse(url="/", status_code=303)
    remove_exhibition_item(db, exhibition_id=exhibition_id, item_id=item_id, user=current_user)
    return RedirectResponse(url=f"/exhibitions?id={exhibition_id}&msg=item_removed", status_code=303)


@router.get("/exhibitions/{exhibition_id}/checklist", response_class=HTMLResponse)
def print_exhibition_checklist_page(
    request: Request,
    exhibition_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "exhibitions"):
        return RedirectResponse(url="/", status_code=303)
    exh, items = get_exhibition_checklist(db, exhibition_id)
    if exh is None:
        raise HTTPException(status_code=404, detail="Exhibition not found.")
    return request.app.state.templates.TemplateResponse(
        request,
        "exhibitions/checklist.html",
        {
            "current_user": current_user,
            "institution_name": get_setting(db, "institution_name", "Collections"),
            "enabled_modules": get_enabled_modules(db),
            "active_tab": "exhibitions",
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
            "exhibition": exh,
            "checklist_items": items,
        },
    )
