"""Core Clients router (/clients): directory, CRUD, optimistic locking, and object linking."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.models import Client, User
from app.security import get_db, require_editor, require_user
from app.services.client_service import (
    ClientLockError,
    assign_objects_to_client,
    create_client,
    delete_client,
    get_client_detail,
    list_clients_with_counts,
    unassign_object_from_client,
    update_client,
)
from app.services.object_service import search_objects_for_picker
from app.services.setup_service import get_setting, is_setup_completed

router = APIRouter()

CLIENT_MESSAGES: dict[str, str] = {
    "created": "Client added.",
    "saved": "Client details saved.",
    "deleted": "Client deleted. Their objects remain safely in the database.",
    "linked": "Object(s) linked to this client.",
    "unlinked": "Object unlinked from this client.",
}


def _clients_base_ctx(db: Session, current_user: User) -> dict[str, Any]:
    return {
        "current_user": current_user,
        "institution_name": get_setting(db, "institution_name", "Shoebox"),
        "active_tab": "clients",
        "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
    }


@router.get("/clients", response_class=HTMLResponse)
def clients_index_page(
    request: Request,
    q: str = "",
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    rows = list_clients_with_counts(db, q=q)
    return request.app.state.templates.TemplateResponse(
        request,
        "clients/index.html",
        {
            **_clients_base_ctx(db, current_user),
            "client_rows": rows,
            "filter_q": q,
            "flash_message": CLIENT_MESSAGES.get(msg, ""),
            "error_message": err or None,
        },
    )


@router.get("/clients/picker", response_class=HTMLResponse)
def clients_object_picker_partial(
    request: Request,
    q: str = "",
    client_id: int | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    existing_oids: set[int] = set()
    if client_id:
        _, active_objs, completed_objs, _ = get_client_detail(db, client_id)
        existing_oids = {o.id for o in active_objs} | {o.id for o in completed_objs}
    objs = search_objects_for_picker(db, q=q, limit=40)
    return request.app.state.templates.TemplateResponse(
        request,
        "clients/_picker_results.html",
        {"picker_objects": objs, "existing_oids": existing_oids},
    )


@router.post("/clients/new")
def create_client_route(
    name: str = Form(...),
    contact_person: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    address: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    try:
        client = create_client(
            db,
            name=name,
            contact_person=contact_person,
            email=email,
            phone=phone,
            address=address,
            notes=notes,
            user=current_user,
        )
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/clients?{qs}", status_code=303)
    return RedirectResponse(url=f"/clients/{client.id}?msg=created", status_code=303)


def _render_client_detail(
    request: Request,
    db: Session,
    *,
    client_id: int,
    current_user: User,
    edit_mode: bool = False,
    flash_message: str = "",
    error_message: str | None = None,
    conflict_error: str | None = None,
    draft_data: dict[str, Any] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    client, active_objects, completed_objects, primary_thumbs = get_client_detail(db, client_id)
    if client is None:
        raise HTTPException(status_code=404, detail="Client not found.")

    existing_oids = {o.id for o in active_objects} | {o.id for o in completed_objects}
    picker_objects = search_objects_for_picker(db, q="", limit=30)

    return request.app.state.templates.TemplateResponse(
        request,
        "clients/detail.html",
        {
            **_clients_base_ctx(db, current_user),
            "client": client,
            "active_objects": active_objects,
            "completed_objects": completed_objects,
            "primary_thumbs": primary_thumbs,
            "existing_oids": existing_oids,
            "picker_objects": picker_objects,
            "edit_mode": edit_mode,
            "draft_data": draft_data,
            "flash_message": flash_message,
            "error_message": error_message,
            "conflict_error": conflict_error,
        },
        status_code=status_code,
    )


@router.get("/clients/{client_id}", response_class=HTMLResponse)
def client_detail_page(
    request: Request,
    client_id: int,
    edit: int = 0,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    return _render_client_detail(
        request,
        db,
        client_id=client_id,
        current_user=current_user,
        edit_mode=bool(edit),
        flash_message=CLIENT_MESSAGES.get(msg, ""),
        error_message=err or None,
    )


@router.post("/clients/{client_id}/edit", response_class=HTMLResponse)
def edit_client_route(
    request: Request,
    client_id: int,
    version: int = Form(0),
    name: str = Form(...),
    contact_person: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    address: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    draft = {
        "name": name,
        "contact_person": contact_person,
        "email": email,
        "phone": phone,
        "address": address,
        "notes": notes,
    }
    try:
        update_client(
            db,
            client_id=client_id,
            expected_version=version,
            name=name,
            contact_person=contact_person,
            email=email,
            phone=phone,
            address=address,
            notes=notes,
            user=current_user,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Client not found.") from exc
    except ClientLockError as exc:
        return _render_client_detail(
            request,
            db,
            client_id=client_id,
            current_user=current_user,
            edit_mode=True,
            conflict_error=exc.message,
            draft_data=draft,
            status_code=409,
        )
    except ValueError as exc:
        return _render_client_detail(
            request,
            db,
            client_id=client_id,
            current_user=current_user,
            edit_mode=True,
            error_message=str(exc),
            draft_data=draft,
            status_code=400,
        )
    return RedirectResponse(url=f"/clients/{client_id}?msg=saved", status_code=303)


@router.post("/clients/{client_id}/delete")
def delete_client_route(
    client_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    try:
        delete_client(db, client_id=client_id, user=current_user)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Client not found.") from exc
    return RedirectResponse(url="/clients?msg=deleted", status_code=303)


@router.post("/clients/{client_id}/objects/add")
async def assign_objects_to_client_route(
    request: Request,
    client_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if db.get(Client, client_id) is None:
        raise HTTPException(status_code=404, detail="Client not found.")
    form = await request.form()
    object_ids: list[int] = []
    for raw in form.getlist("object_ids"):
        for part in str(raw).split(","):
            s = part.strip()
            if s.isdigit():
                object_ids.append(int(s))
    try:
        assign_objects_to_client(db, client_id=client_id, object_ids=object_ids, user=current_user)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Client not found.") from exc
    return RedirectResponse(url=f"/clients/{client_id}?msg=linked", status_code=303)


@router.post("/clients/{client_id}/objects/{object_id}/remove")
def unassign_object_from_client_route(
    client_id: int,
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    try:
        unassign_object_from_client(db, client_id=client_id, object_id=object_id, user=current_user)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Client not found.") from exc
    return RedirectResponse(url=f"/clients/{client_id}?msg=unlinked", status_code=303)
