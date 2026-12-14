"""Unified Loans module router (outgoing & incoming loans, gated by MODULE_REGISTRY)."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.models import Loan, User
from app.modules import get_enabled_modules, is_module_enabled
from app.security import get_db, require_user
from app.services.loan_service import (
    LoanLockError,
    add_loan_document,
    add_objects_to_loan,
    create_loan,
    delete_loan,
    delete_loan_document,
    effective_loan_status,
    generate_next_loan_number,
    get_loan_detail,
    list_loans_and_counts,
    loan_status_presentation,
    remove_object_from_loan,
    update_loan,
    update_loan_object_notes,
)
from app.services.object_service import resolve_start_with_object_ids, search_objects_for_picker
from app.services.setup_service import get_setting, is_setup_completed

router = APIRouter()

LOAN_MESSAGES = {
    "created": "Loan created.",
    "saved": "Loan updated.",
    "deleted": "Loan deleted.",
    "objects_added": "Added objects to loan.",
    "note_saved": "Loan object note saved.",
    "object_removed": "Removed object from loan.",
    "doc_added": "Loan document attached.",
    "doc_deleted": "Loan document removed.",
}

BUCKET_TITLES: dict[tuple[str, str], str] = {
    ("", "all"): "All loans",
    ("outgoing", "all"): "Outgoing loans",
    ("outgoing", "active"): "Active outgoing loans",
    ("outgoing", "pending"): "Outgoing — Pending agreements",
    ("outgoing", "overdue"): "Outgoing — Overdue",
    ("outgoing", "returned"): "Outgoing — Returned",
    ("incoming", "all"): "Incoming loans",
    ("incoming", "active"): "Active incoming loans",
    ("incoming", "pending"): "Incoming — Pending agreements",
    ("incoming", "overdue"): "Incoming — Overdue",
    ("incoming", "returned"): "Incoming — Returned",
}


@router.get("/loans", response_class=HTMLResponse)
def loans_index_page(
    request: Request,
    direction: str = "",
    bucket: str = "all",
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    if not is_module_enabled(db, "loans"):
        return RedirectResponse(url="/", status_code=303)

    dir_clean = direction.strip().lower() if direction.strip().lower() in ("outgoing", "incoming") else ""
    bucket_clean = bucket.strip().lower() if bucket.strip().lower() in ("all", "active", "pending", "overdue", "returned") else "all"
    rows, counts = list_loans_and_counts(db, direction_filter=dir_clean, bucket=bucket_clean)
    heading = BUCKET_TITLES.get((dir_clean, bucket_clean), "Loans")

    return request.app.state.templates.TemplateResponse(
        request,
        "loans/index.html",
        {
            "current_user": current_user,
            "institution_name": get_setting(db, "institution_name", "Collections"),
            "enabled_modules": get_enabled_modules(db),
            "active_tab": "loans",
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
            "direction_filter": dir_clean,
            "bucket": bucket_clean,
            "heading": heading,
            "loan_rows": rows,
            "counts": counts,
            "suggested_loan_number": generate_next_loan_number(db, dir_clean or "outgoing"),
            "flash_message": LOAN_MESSAGES.get(msg, ""),
            "error_message": err or None,
        },
    )


@router.get("/loans/picker", response_class=HTMLResponse)
def loans_object_picker_partial(
    request: Request,
    q: str = "",
    loan_id: int | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "loans"):
        return HTMLResponse("", status_code=403)
    existing_oids: set[int] = set()
    if loan_id:
        _, entries, _ = get_loan_detail(db, loan_id)
        existing_oids = {e["obj"].id for e in entries}
    objs = search_objects_for_picker(db, q=q, limit=40)
    return request.app.state.templates.TemplateResponse(
        request,
        "exhibitions/_picker_results.html",
        {"picker_objects": objs, "existing_oids": existing_oids},
    )


@router.post("/loans/new")
def create_loan_route(
    loan_number: str = Form(""),
    direction: str = Form("outgoing"),
    counterparty_name: str = Form(...),
    contact_details: str = Form(""),
    start_date: str = Form(""),
    end_date: str = Form(""),
    status: str = Form("requested"),
    next_step: str = Form(""),
    notes: str = Form(""),
    start_with: str = Form("empty"),
    selected_ids: str = Form(""),
    search_q: str = Form(""),
    search_scope: str = Form("all"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "loans"):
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
        loan = create_loan(
            db,
            loan_number_raw=loan_number,
            direction=direction,
            counterparty_name=counterparty_name,
            contact_details=contact_details,
            start_date_raw=start_date,
            end_date_raw=end_date,
            status=status,
            next_step=next_step,
            notes=notes,
            initial_object_ids=initial_ids,
            user=current_user,
        )
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/loans?{qs}", status_code=303)

    return RedirectResponse(url=f"/loans/{loan.id}?msg=created", status_code=303)


def _render_loan_detail(
    request: Request,
    db: Session,
    *,
    loan: Loan,
    current_user: User,
    edit_mode: bool = False,
    flash_message: str = "",
    error_message: str | None = None,
    conflict_error: str | None = None,
    draft_data: dict[str, Any] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    _, object_entries, documents = get_loan_detail(db, loan.id)
    _, counts = list_loans_and_counts(db)
    eff_status = effective_loan_status(loan)
    status_label, status_dot = loan_status_presentation(eff_status, loan.direction)
    existing_oids = {e["obj"].id for e in object_entries}
    picker_objects = search_objects_for_picker(db, q="", limit=30)

    return request.app.state.templates.TemplateResponse(
        request,
        "loans/detail.html",
        {
            "current_user": current_user,
            "institution_name": get_setting(db, "institution_name", "Collections"),
            "enabled_modules": get_enabled_modules(db),
            "active_tab": "loans",
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
            "loan": loan,
            "effective_status": eff_status,
            "status_label": status_label,
            "status_dot": status_dot,
            "object_entries": object_entries,
            "documents": documents,
            "counts": counts,
            "picker_objects": picker_objects,
            "existing_oids": existing_oids,
            "edit_mode": edit_mode,
            "draft_data": draft_data,
            "flash_message": flash_message,
            "error_message": error_message,
            "conflict_error": conflict_error,
        },
        status_code=status_code,
    )


@router.get("/loans/{loan_id}", response_class=HTMLResponse)
def loan_detail_page(
    request: Request,
    loan_id: int,
    edit: int = 0,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    if not is_module_enabled(db, "loans"):
        return RedirectResponse(url="/", status_code=303)

    loan = db.get(Loan, loan_id)
    if loan is None:
        raise HTTPException(status_code=404, detail="Loan not found.")

    return _render_loan_detail(
        request,
        db,
        loan=loan,
        current_user=current_user,
        edit_mode=bool(edit),
        flash_message=LOAN_MESSAGES.get(msg, ""),
        error_message=err or None,
    )


@router.post("/loans/{loan_id}/edit", response_class=HTMLResponse)
def update_loan_route(
    request: Request,
    loan_id: int,
    version: int = Form(...),
    loan_number: str = Form(...),
    direction: str = Form("outgoing"),
    counterparty_name: str = Form(...),
    contact_details: str = Form(""),
    start_date: str = Form(""),
    end_date: str = Form(""),
    status: str = Form("requested"),
    next_step: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "loans"):
        return RedirectResponse(url="/", status_code=303)

    draft = {
        "loan_number": loan_number,
        "direction": direction,
        "counterparty_name": counterparty_name,
        "contact_details": contact_details,
        "start_date": start_date,
        "end_date": end_date,
        "status": status,
        "next_step": next_step,
        "notes": notes,
    }
    try:
        update_loan(
            db,
            loan_id=loan_id,
            expected_version=version,
            loan_number_raw=loan_number,
            direction=direction,
            counterparty_name=counterparty_name,
            contact_details=contact_details,
            start_date_raw=start_date,
            end_date_raw=end_date,
            status=status,
            next_step=next_step,
            notes=notes,
            user=current_user,
        )
        return RedirectResponse(url=f"/loans/{loan_id}?msg=saved", status_code=303)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Loan not found.") from exc
    except LoanLockError as exc:
        fresh_loan = db.get(Loan, loan_id)
        assert fresh_loan is not None
        return _render_loan_detail(
            request,
            db,
            loan=fresh_loan,
            current_user=current_user,
            edit_mode=True,
            conflict_error=exc.message,
            draft_data=draft,
            status_code=409,
        )
    except ValueError as exc:
        fresh_loan = db.get(Loan, loan_id)
        assert fresh_loan is not None
        return _render_loan_detail(
            request,
            db,
            loan=fresh_loan,
            current_user=current_user,
            edit_mode=True,
            error_message=str(exc),
            draft_data=draft,
            status_code=400,
        )


@router.post("/loans/{loan_id}/delete")
def delete_loan_route(
    request: Request,
    loan_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "loans"):
        return RedirectResponse(url="/", status_code=303)
    try:
        delete_loan(db, request.app.state.config, loan_id=loan_id, user=current_user)
    except LookupError:
        pass
    return RedirectResponse(url="/loans?msg=deleted", status_code=303)


@router.post("/loans/{loan_id}/objects/add")
async def add_objects_to_loan_route(
    request: Request,
    loan_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "loans"):
        return RedirectResponse(url="/", status_code=303)
    form = await request.form()
    selected = [int(str(v)) for v in form.getlist("object_ids") if str(v).isdigit()]
    acc_raw = str(form.get("accession_numbers") or "")
    try:
        add_objects_to_loan(
            db,
            loan_id=loan_id,
            object_ids=selected,
            accession_numbers_raw=acc_raw,
            user=current_user,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Loan not found.") from exc
    return RedirectResponse(url=f"/loans/{loan_id}?msg=objects_added", status_code=303)


@router.post("/loans/{loan_id}/objects/{loan_object_id}/notes")
def update_loan_object_notes_route(
    loan_id: int,
    loan_object_id: int,
    notes: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "loans"):
        return RedirectResponse(url="/", status_code=303)
    try:
        update_loan_object_notes(
            db,
            loan_id=loan_id,
            loan_object_id=loan_object_id,
            notes=notes,
            user=current_user,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Loan object entry not found.") from exc
    return RedirectResponse(url=f"/loans/{loan_id}?msg=note_saved", status_code=303)


@router.post("/loans/{loan_id}/objects/{loan_object_id}/remove")
def remove_loan_object_route(
    loan_id: int,
    loan_object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "loans"):
        return RedirectResponse(url="/", status_code=303)
    remove_object_from_loan(db, loan_id=loan_id, loan_object_id=loan_object_id, user=current_user)
    return RedirectResponse(url=f"/loans/{loan_id}?msg=object_removed", status_code=303)


@router.post("/loans/{loan_id}/documents")
async def upload_loan_document_route(
    request: Request,
    loan_id: int,
    file: UploadFile = File(...),
    title: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "loans"):
        return RedirectResponse(url="/", status_code=303)
    loan = db.get(Loan, loan_id)
    if loan is None:
        raise HTTPException(status_code=404, detail="Loan not found.")
    data_bytes = await file.read()
    try:
        add_loan_document(
            db,
            request.app.state.config,
            loan=loan,
            filename=file.filename or "loan_agreement.pdf",
            content_type=file.content_type,
            data_bytes=data_bytes,
            title=title,
            user=current_user,
        )
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/loans/{loan_id}?{qs}", status_code=303)
    return RedirectResponse(url=f"/loans/{loan_id}?msg=doc_added", status_code=303)


@router.post("/loans/{loan_id}/documents/{doc_id}/delete")
def delete_loan_document_route(
    request: Request,
    loan_id: int,
    doc_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "loans"):
        return RedirectResponse(url="/", status_code=303)
    loan = db.get(Loan, loan_id)
    if loan is None:
        raise HTTPException(status_code=404, detail="Loan not found.")
    delete_loan_document(db, request.app.state.config, loan=loan, doc_id=doc_id, user=current_user)
    return RedirectResponse(url=f"/loans/{loan_id}?msg=doc_deleted", status_code=303)


@router.get("/loans/{loan_id}/agreement", response_class=HTMLResponse)
def print_loan_agreement_page(
    request: Request,
    loan_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "loans"):
        return RedirectResponse(url="/", status_code=303)
    loan, object_entries, _ = get_loan_detail(db, loan_id)
    if loan is None:
        raise HTTPException(status_code=404, detail="Loan not found.")
    return request.app.state.templates.TemplateResponse(
        request,
        "loans/agreement.html",
        {
            "current_user": current_user,
            "institution_name": get_setting(db, "institution_name", "Collections"),
            "enabled_modules": get_enabled_modules(db),
            "active_tab": "loans",
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
            "loan": loan,
            "object_entries": object_entries,
        },
    )
