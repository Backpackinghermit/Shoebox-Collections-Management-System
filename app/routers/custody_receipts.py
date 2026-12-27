"""Drop-Off / Intake Receipt and Return / Pick-Up Receipt router."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import CollectionObject, ConditionReport, CustodyReceipt, User
from app.security import get_db, require_editor, require_user
from app.services.custody_receipt_service import (
    DEFAULT_RECEIPT_TITLES,
    RECEIPT_TYPE_LABELS,
    build_default_receipt_context,
    delete_custody_receipt,
    hydrate_receipt_context,
    save_custody_receipt,
    serialize_condition_reports_for_picker,
)
from app.services.media_service import add_object_document_from_upload
from app.services.object_service import COMPLETED_STATUS
from app.services.setup_service import get_setting, get_studio_profile, is_setup_completed

router = APIRouter()


def _load_object_for_receipt(db: Session, object_id: int) -> CollectionObject:
    obj = db.execute(
        select(CollectionObject)
        .where(CollectionObject.id == object_id)
        .options(
            selectinload(CollectionObject.client),
            selectinload(CollectionObject.condition_reports),
            selectinload(CollectionObject.custody_receipts).selectinload(CustodyReceipt.documents),
        )
    ).scalar_one_or_none()
    if obj is None:
        raise HTTPException(status_code=404, detail="Object not found.")
    return obj


def _load_receipt_for_object(
    db: Session, obj: CollectionObject, receipt_id: int
) -> CustodyReceipt:
    rec = db.execute(
        select(CustodyReceipt)
        .where(CustodyReceipt.id == receipt_id, CustodyReceipt.object_id == obj.id)
        .options(
            selectinload(CustodyReceipt.documents),
            selectinload(CustodyReceipt.condition_report),
        )
    ).scalar_one_or_none()
    if rec is None:
        raise HTTPException(status_code=404, detail="Custody receipt not found.")
    return rec


def _render_receipt_builder(
    *,
    request: Request,
    db: Session,
    current_user: User,
    obj: CollectionObject,
    receipt: CustodyReceipt | None,
    ctx: dict,
    flash_message: str = "",
    error_message: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    studio = get_studio_profile(db)
    cond_reports = sorted(obj.condition_reports, key=lambda r: (r.checked_date, r.id), reverse=True)
    return request.app.state.templates.TemplateResponse(
        request,
        "custody_receipts/builder.html",
        {
            "current_user": current_user,
            "institution_name": studio["institution_name"],
            "active_tab": "completed" if obj.status == COMPLETED_STATUS else "objects",
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
            "obj": obj,
            "receipt": receipt,
            "ctx": ctx,
            "completed_status": COMPLETED_STATUS,
            "receipt_type_label": RECEIPT_TYPE_LABELS[ctx["receipt_type"]],
            "default_titles": DEFAULT_RECEIPT_TITLES,
            "condition_reports": cond_reports,
            "cond_reports_json": serialize_condition_reports_for_picker(obj),
            "flash_message": flash_message,
            "error_message": error_message,
        },
        status_code=status_code,
    )


def _doc_type_for_receipt(receipt_type: str) -> str:
    return "Return receipt" if receipt_type == "return" else "Drop-off receipt"


@router.get("/objects/{object_id}/receipts/new", response_class=HTMLResponse)
def new_custody_receipt_page(
    request: Request,
    object_id: int,
    type: str = "dropoff",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    obj = _load_object_for_receipt(db, object_id)
    ctx = build_default_receipt_context(db, obj, current_user, receipt_type=type)
    return _render_receipt_builder(
        request=request,
        db=db,
        current_user=current_user,
        obj=obj,
        receipt=None,
        ctx=ctx,
    )


@router.post("/objects/{object_id}/receipts/new")
async def create_custody_receipt_route(
    request: Request,
    object_id: int,
    receipt_type: str = Form("dropoff"),
    receipt_number: str = Form(""),
    title: str = Form(""),
    status: str = Form("final"),
    after_save: str = Form("finish"),
    receipt_date: str = Form(""),
    receipt_time: str = Form(""),
    location_text: str = Form(""),
    condition_report_id: str = Form(""),
    accompanying_items: str = Form(""),
    condition_summary: str = Form(""),
    terms_text: str = Form(""),
    exceptions_notes: str = Form(""),
    client_printed_name: str = Form(""),
    client_title: str = Form(""),
    conservator_printed_name: str = Form(""),
    conservator_title: str = Form(""),
    lh_0: str = Form(""),
    lh_1: str = Form(""),
    lh_2: str = Form(""),
    lh_3: str = Form(""),
    lh_4: str = Form(""),
    accent_color: str = Form("#2f7a68"),
    client_name: str = Form(""),
    contact_person: str = Form(""),
    client_email: str = Form(""),
    client_phone: str = Form(""),
    accession_number: str = Form(""),
    client_reference: str = Form(""),
    object_title: str = Form(""),
    maker: str = Form(""),
    period: str = Form(""),
    materials: str = Form(""),
    dimensions: str = Form(""),
    report_number: str = Form(""),
    report_date: str = Form(""),
    set_intake_date: str | None = Form(None),
    mark_completed: str | None = Form(None),
    attachment: UploadFile | None = File(None),
    attachment_title: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_for_receipt(db, object_id)
    effective_status = "draft" if after_save == "draft" else status
    try:
        rec = save_custody_receipt(
            db,
            obj=obj,
            receipt=None,
            receipt_type=receipt_type,
            receipt_number=receipt_number,
            title=title,
            status=effective_status,
            receipt_date_raw=receipt_date,
            receipt_time=receipt_time,
            location_text=location_text,
            condition_report_id_raw=condition_report_id,
            accompanying_items=accompanying_items,
            condition_summary=condition_summary,
            terms_text=terms_text,
            exceptions_notes=exceptions_notes,
            client_printed_name=client_printed_name,
            client_title=client_title,
            conservator_printed_name=conservator_printed_name,
            conservator_title=conservator_title,
            lh_lines=[lh_0, lh_1, lh_2, lh_3, lh_4],
            accent_color=accent_color,
            client_name=client_name,
            contact_person=contact_person,
            client_email=client_email,
            client_phone=client_phone,
            accession_number=accession_number,
            client_reference=client_reference,
            object_title=object_title,
            maker=maker,
            period=period,
            materials=materials,
            dimensions=dimensions,
            report_number=report_number,
            report_date=report_date,
            set_intake_date=(set_intake_date == "true"),
            mark_completed=(mark_completed == "true"),
            user=current_user,
        )
    except ValueError as exc:
        db.rollback()
        ctx = build_default_receipt_context(db, obj, current_user, receipt_type=receipt_type)
        return _render_receipt_builder(
            request=request,
            db=db,
            current_user=current_user,
            obj=obj,
            receipt=None,
            ctx=ctx,
            error_message=str(exc),
            status_code=400,
        )

    saved_doc_path = None
    if attachment is not None and (attachment.filename or "").strip():
        try:
            doc = await add_object_document_from_upload(
                db,
                request.app.state.config,
                obj=obj,
                upload_file=attachment,
                title=(attachment_title or "").strip()
                or f"{rec.receipt_number} ({rec.receipt_date.isoformat()})",
                doc_type=_doc_type_for_receipt(rec.receipt_type),
                custody_receipt_id=rec.id,
                user=current_user,
                auto_commit=False,
            )
            saved_doc_path = request.app.state.config.media_dir / doc.file_path
        except ValueError as exc:
            db.rollback()
            ctx = build_default_receipt_context(db, obj, current_user, receipt_type=receipt_type)
            return _render_receipt_builder(
                request=request,
                db=db,
                current_user=current_user,
                obj=obj,
                receipt=None,
                ctx=ctx,
                error_message=str(exc),
                status_code=400,
            )

    try:
        db.commit()
    except Exception:
        db.rollback()
        if saved_doc_path is not None:
            saved_doc_path.unlink(missing_ok=True)
        raise

    if after_save == "print":
        return RedirectResponse(
            url=f"/objects/{object_id}/receipts/{rec.id}/print", status_code=303
        )
    if after_save == "draft":
        return RedirectResponse(
            url=f"/objects/{object_id}/receipts/{rec.id}/edit?msg=draft_saved",
            status_code=303,
        )
    return RedirectResponse(
        url=f"/objects/{object_id}?tab=custody&msg=receipt_saved", status_code=303
    )


@router.get("/objects/{object_id}/receipts/{receipt_id}/edit", response_class=HTMLResponse)
def edit_custody_receipt_page(
    request: Request,
    object_id: int,
    receipt_id: int,
    msg: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    obj = _load_object_for_receipt(db, object_id)
    rec = _load_receipt_for_object(db, obj, receipt_id)
    ctx = hydrate_receipt_context(db, obj, rec)
    flash_map = {
        "draft_saved": "Receipt draft saved.",
        "receipt_saved": "Custody receipt saved.",
    }
    return _render_receipt_builder(
        request=request,
        db=db,
        current_user=current_user,
        obj=obj,
        receipt=rec,
        ctx=ctx,
        flash_message=flash_map.get(msg, ""),
    )


@router.post("/objects/{object_id}/receipts/{receipt_id}/edit")
async def update_custody_receipt_route(
    request: Request,
    object_id: int,
    receipt_id: int,
    receipt_type: str = Form("dropoff"),
    receipt_number: str = Form(""),
    title: str = Form(""),
    status: str = Form("final"),
    after_save: str = Form("finish"),
    receipt_date: str = Form(""),
    receipt_time: str = Form(""),
    location_text: str = Form(""),
    condition_report_id: str = Form(""),
    accompanying_items: str = Form(""),
    condition_summary: str = Form(""),
    terms_text: str = Form(""),
    exceptions_notes: str = Form(""),
    client_printed_name: str = Form(""),
    client_title: str = Form(""),
    conservator_printed_name: str = Form(""),
    conservator_title: str = Form(""),
    lh_0: str = Form(""),
    lh_1: str = Form(""),
    lh_2: str = Form(""),
    lh_3: str = Form(""),
    lh_4: str = Form(""),
    accent_color: str = Form("#2f7a68"),
    client_name: str = Form(""),
    contact_person: str = Form(""),
    client_email: str = Form(""),
    client_phone: str = Form(""),
    accession_number: str = Form(""),
    client_reference: str = Form(""),
    object_title: str = Form(""),
    maker: str = Form(""),
    period: str = Form(""),
    materials: str = Form(""),
    dimensions: str = Form(""),
    report_number: str = Form(""),
    report_date: str = Form(""),
    set_intake_date: str | None = Form(None),
    mark_completed: str | None = Form(None),
    attachment: UploadFile | None = File(None),
    attachment_title: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_for_receipt(db, object_id)
    rec = _load_receipt_for_object(db, obj, receipt_id)
    effective_status = "draft" if after_save == "draft" else status
    try:
        save_custody_receipt(
            db,
            obj=obj,
            receipt=rec,
            receipt_type=receipt_type,
            receipt_number=receipt_number,
            title=title,
            status=effective_status,
            receipt_date_raw=receipt_date,
            receipt_time=receipt_time,
            location_text=location_text,
            condition_report_id_raw=condition_report_id,
            accompanying_items=accompanying_items,
            condition_summary=condition_summary,
            terms_text=terms_text,
            exceptions_notes=exceptions_notes,
            client_printed_name=client_printed_name,
            client_title=client_title,
            conservator_printed_name=conservator_printed_name,
            conservator_title=conservator_title,
            lh_lines=[lh_0, lh_1, lh_2, lh_3, lh_4],
            accent_color=accent_color,
            client_name=client_name,
            contact_person=contact_person,
            client_email=client_email,
            client_phone=client_phone,
            accession_number=accession_number,
            client_reference=client_reference,
            object_title=object_title,
            maker=maker,
            period=period,
            materials=materials,
            dimensions=dimensions,
            report_number=report_number,
            report_date=report_date,
            set_intake_date=(set_intake_date == "true"),
            mark_completed=(mark_completed == "true"),
            user=current_user,
        )
    except ValueError as exc:
        db.rollback()
        return _render_receipt_builder(
            request=request,
            db=db,
            current_user=current_user,
            obj=obj,
            receipt=rec,
            ctx=hydrate_receipt_context(db, obj, rec),
            error_message=str(exc),
            status_code=400,
        )

    saved_doc_path = None
    if attachment is not None and (attachment.filename or "").strip():
        try:
            doc = await add_object_document_from_upload(
                db,
                request.app.state.config,
                obj=obj,
                upload_file=attachment,
                title=(attachment_title or "").strip()
                or f"{rec.receipt_number} ({rec.receipt_date.isoformat()})",
                doc_type=_doc_type_for_receipt(rec.receipt_type),
                custody_receipt_id=rec.id,
                user=current_user,
                auto_commit=False,
            )
            saved_doc_path = request.app.state.config.media_dir / doc.file_path
        except ValueError as exc:
            db.rollback()
            return _render_receipt_builder(
                request=request,
                db=db,
                current_user=current_user,
                obj=obj,
                receipt=rec,
                ctx=hydrate_receipt_context(db, obj, rec),
                error_message=str(exc),
                status_code=400,
            )

    try:
        db.commit()
    except Exception:
        db.rollback()
        if saved_doc_path is not None:
            saved_doc_path.unlink(missing_ok=True)
        raise

    if after_save == "print":
        return RedirectResponse(
            url=f"/objects/{object_id}/receipts/{rec.id}/print", status_code=303
        )
    if after_save == "draft":
        return RedirectResponse(
            url=f"/objects/{object_id}/receipts/{rec.id}/edit?msg=draft_saved",
            status_code=303,
        )
    return RedirectResponse(
        url=f"/objects/{object_id}?tab=custody&msg=receipt_saved", status_code=303
    )


@router.get("/objects/{object_id}/receipts/{receipt_id}/print", response_class=HTMLResponse)
def print_custody_receipt_page(
    request: Request,
    object_id: int,
    receipt_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    obj = _load_object_for_receipt(db, object_id)
    rec = _load_receipt_for_object(db, obj, receipt_id)
    ctx = hydrate_receipt_context(db, obj, rec)
    return request.app.state.templates.TemplateResponse(
        request,
        "custody_receipts/print.html",
        {
            "current_user": current_user,
            "obj": obj,
            "receipt": rec,
            "ctx": ctx,
            "linked_cr": db.get(ConditionReport, rec.condition_report_id)
            if rec.condition_report_id
            else None,
        },
    )


@router.post("/objects/{object_id}/receipts/{receipt_id}/delete")
def delete_custody_receipt_route(
    object_id: int,
    receipt_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_for_receipt(db, object_id)
    rec = _load_receipt_for_object(db, obj, receipt_id)
    delete_custody_receipt(db, obj=obj, receipt=rec, user=current_user)
    return RedirectResponse(
        url=f"/objects/{object_id}?tab=custody&msg=receipt_deleted",
        status_code=303,
    )
