"""Treatment Proposal & Authorization and Final Treatment Report router."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import CollectionObject, ConditionReport, TreatmentRecord, User
from app.security import get_db, require_editor, require_user
from app.services.condition_report_service import serialize_object_images
from app.services.custody_receipt_service import serialize_condition_reports_for_picker
from app.services.media_service import (
    MAX_IMAGE_BYTES,
    add_object_document_from_upload,
    add_object_image,
    ensure_image_preview,
    read_upload_bounded,
)
from app.services.object_service import COMPLETED_STATUS, DEFAULT_CONDITION_OPTIONS
from app.services.setup_service import get_setting, get_studio_profile, is_setup_completed
from app.services.treatment_service import (
    TREATMENT_TYPE_LABELS,
    approve_treatment_proposal,
    build_default_treatment_payload,
    delete_treatment_record,
    hydrate_treatment_payload,
    save_treatment_record,
)

router = APIRouter()


def _load_object_for_treatment(db: Session, object_id: int) -> CollectionObject:
    obj = db.execute(
        select(CollectionObject)
        .where(CollectionObject.id == object_id)
        .options(
            selectinload(CollectionObject.client),
            selectinload(CollectionObject.images),
            selectinload(CollectionObject.condition_reports),
            selectinload(CollectionObject.treatment_records).selectinload(TreatmentRecord.documents),
        )
    ).scalar_one_or_none()
    if obj is None:
        raise HTTPException(status_code=404, detail="Object not found.")
    return obj


def _load_treatment_for_object(
    db: Session, obj: CollectionObject, record_id: int
) -> TreatmentRecord:
    rec = db.execute(
        select(TreatmentRecord)
        .where(TreatmentRecord.id == record_id, TreatmentRecord.object_id == obj.id)
        .options(
            selectinload(TreatmentRecord.documents),
            selectinload(TreatmentRecord.condition_report),
            selectinload(TreatmentRecord.source_proposal),
        )
    ).scalar_one_or_none()
    if rec is None:
        raise HTTPException(status_code=404, detail="Treatment record not found.")
    return rec


def _doc_type_for_treatment(record_type: str) -> str:
    return "Treatment report" if record_type == "report" else "Treatment proposal"


def _render_treatment_builder(
    *,
    request: Request,
    db: Session,
    current_user: User,
    obj: CollectionObject,
    record: TreatmentRecord | None,
    payload: dict,
    flash_message: str = "",
    error_message: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    studio = get_studio_profile(db)
    cond_reports = sorted(obj.condition_reports, key=lambda r: (r.checked_date, r.id), reverse=True)
    proposals = sorted(
        (t for t in obj.treatment_records if t.record_type == "proposal"),
        key=lambda t: (t.record_date, t.id),
        reverse=True,
    )
    condition_options = list(DEFAULT_CONDITION_OPTIONS)
    cur_post_cond = payload.get("post_treatment_condition") or obj.condition or "Good"
    if cur_post_cond and cur_post_cond not in condition_options:
        condition_options.append(cur_post_cond)

    return request.app.state.templates.TemplateResponse(
        request,
        "treatments/builder.html",
        {
            "current_user": current_user,
            "institution_name": studio["institution_name"],
            "active_tab": "completed" if obj.status == COMPLETED_STATUS else "objects",
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
            "obj": obj,
            "record": record,
            "payload": payload,
            "object_images": serialize_object_images(obj),
            "condition_reports": cond_reports,
            "cond_reports_json": serialize_condition_reports_for_picker(obj),
            "proposals": proposals,
            "condition_options": condition_options,
            "completed_status": COMPLETED_STATUS,
            "type_label": TREATMENT_TYPE_LABELS[payload["record_type"]],
            "flash_message": flash_message,
            "error_message": error_message,
        },
        status_code=status_code,
    )


@router.get("/objects/{object_id}/treatments/new", response_class=HTMLResponse)
def new_treatment_page(
    request: Request,
    object_id: int,
    type: str = "proposal",
    from_proposal: int | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    obj = _load_object_for_treatment(db, object_id)
    src_prop = None
    if from_proposal:
        src_prop = db.execute(
            select(TreatmentRecord).where(
                TreatmentRecord.id == from_proposal,
                TreatmentRecord.object_id == obj.id,
                TreatmentRecord.record_type == "proposal",
            )
        ).scalar_one_or_none()
    payload = build_default_treatment_payload(
        db,
        obj,
        current_user,
        record_type=type,
        from_proposal=src_prop,
    )
    return _render_treatment_builder(
        request=request,
        db=db,
        current_user=current_user,
        obj=obj,
        record=None,
        payload=payload,
    )


@router.post("/objects/{object_id}/treatments/new")
async def create_treatment_route(
    request: Request,
    object_id: int,
    record_type: str = Form("proposal"),
    record_data_json: str = Form(...),
    title: str = Form(""),
    status: str = Form("final"),
    after_save: str = Form("finish"),
    authorization_status: str = Form("pending"),
    condition_report_id: str = Form(""),
    source_proposal_id: str = Form(""),
    post_treatment_condition: str = Form("Good"),
    approved_by: str = Form(""),
    approved_date: str = Form(""),
    include_signatures: str | None = Form(None),
    terms_text: str = Form(""),
    client_printed_name: str = Form(""),
    client_title: str = Form(""),
    conservator_printed_name: str = Form(""),
    conservator_title: str = Form(""),
    sync_object_status: str | None = Form(None),
    mark_ready_for_pickup: str | None = Form(None),
    update_object_condition: str | None = Form(None),
    attachment: UploadFile | None = File(None),
    attachment_title: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_for_treatment(db, object_id)
    effective_status = "draft" if after_save == "draft" else status
    try:
        rec = save_treatment_record(
            db,
            obj=obj,
            record=None,
            record_type=record_type,
            record_data_json=record_data_json,
            title=title,
            status=effective_status,
            authorization_status=authorization_status,
            condition_report_id_raw=condition_report_id,
            source_proposal_id_raw=source_proposal_id,
            post_treatment_condition=post_treatment_condition,
            approved_by=approved_by,
            approved_date_raw=approved_date,
            include_signatures=(include_signatures == "true"),
            terms_text=terms_text,
            client_printed_name=client_printed_name,
            client_title=client_title,
            conservator_printed_name=conservator_printed_name,
            conservator_title=conservator_title,
            sync_object_status=(sync_object_status == "true"),
            mark_ready_for_pickup=(mark_ready_for_pickup == "true"),
            update_object_condition=(update_object_condition == "true"),
            user=current_user,
        )
    except ValueError as exc:
        db.rollback()
        payload = build_default_treatment_payload(db, obj, current_user, record_type=record_type)
        return _render_treatment_builder(
            request=request,
            db=db,
            current_user=current_user,
            obj=obj,
            record=None,
            payload=payload,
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
                or f"{rec.record_number} ({rec.record_date.isoformat()})",
                doc_type=_doc_type_for_treatment(rec.record_type),
                treatment_record_id=rec.id,
                user=current_user,
                auto_commit=False,
            )
            saved_doc_path = request.app.state.config.media_dir / doc.file_path
        except ValueError as exc:
            db.rollback()
            payload = build_default_treatment_payload(db, obj, current_user, record_type=record_type)
            return _render_treatment_builder(
                request=request,
                db=db,
                current_user=current_user,
                obj=obj,
                record=None,
                payload=payload,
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
            url=f"/objects/{object_id}/treatments/{rec.id}/print", status_code=303
        )
    if after_save == "draft":
        return RedirectResponse(
            url=f"/objects/{object_id}/treatments/{rec.id}/edit?msg=draft_saved",
            status_code=303,
        )
    return RedirectResponse(
        url=f"/objects/{object_id}?tab=treatment&msg=treatment_saved", status_code=303
    )


@router.get("/objects/{object_id}/treatments/{record_id}/edit", response_class=HTMLResponse)
def edit_treatment_page(
    request: Request,
    object_id: int,
    record_id: int,
    msg: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    obj = _load_object_for_treatment(db, object_id)
    rec = _load_treatment_for_object(db, obj, record_id)
    payload = hydrate_treatment_payload(db, obj, rec)
    flash_map = {
        "draft_saved": "Treatment draft saved.",
        "treatment_saved": "Treatment record saved.",
    }
    return _render_treatment_builder(
        request=request,
        db=db,
        current_user=current_user,
        obj=obj,
        record=rec,
        payload=payload,
        flash_message=flash_map.get(msg, ""),
    )


@router.post("/objects/{object_id}/treatments/{record_id}/edit")
async def update_treatment_route(
    request: Request,
    object_id: int,
    record_id: int,
    record_type: str = Form("proposal"),
    record_data_json: str = Form(...),
    title: str = Form(""),
    status: str = Form("final"),
    after_save: str = Form("finish"),
    authorization_status: str = Form("pending"),
    condition_report_id: str = Form(""),
    source_proposal_id: str = Form(""),
    post_treatment_condition: str = Form("Good"),
    approved_by: str = Form(""),
    approved_date: str = Form(""),
    include_signatures: str | None = Form(None),
    terms_text: str = Form(""),
    client_printed_name: str = Form(""),
    client_title: str = Form(""),
    conservator_printed_name: str = Form(""),
    conservator_title: str = Form(""),
    sync_object_status: str | None = Form(None),
    mark_ready_for_pickup: str | None = Form(None),
    update_object_condition: str | None = Form(None),
    attachment: UploadFile | None = File(None),
    attachment_title: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_for_treatment(db, object_id)
    rec = _load_treatment_for_object(db, obj, record_id)
    effective_status = "draft" if after_save == "draft" else status
    try:
        save_treatment_record(
            db,
            obj=obj,
            record=rec,
            record_type=record_type,
            record_data_json=record_data_json,
            title=title,
            status=effective_status,
            authorization_status=authorization_status,
            condition_report_id_raw=condition_report_id,
            source_proposal_id_raw=source_proposal_id,
            post_treatment_condition=post_treatment_condition,
            approved_by=approved_by,
            approved_date_raw=approved_date,
            include_signatures=(include_signatures == "true"),
            terms_text=terms_text,
            client_printed_name=client_printed_name,
            client_title=client_title,
            conservator_printed_name=conservator_printed_name,
            conservator_title=conservator_title,
            sync_object_status=(sync_object_status == "true"),
            mark_ready_for_pickup=(mark_ready_for_pickup == "true"),
            update_object_condition=(update_object_condition == "true"),
            user=current_user,
        )
    except ValueError as exc:
        db.rollback()
        return _render_treatment_builder(
            request=request,
            db=db,
            current_user=current_user,
            obj=obj,
            record=rec,
            payload=hydrate_treatment_payload(db, obj, rec),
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
                or f"{rec.record_number} ({rec.record_date.isoformat()})",
                doc_type=_doc_type_for_treatment(rec.record_type),
                treatment_record_id=rec.id,
                user=current_user,
                auto_commit=False,
            )
            saved_doc_path = request.app.state.config.media_dir / doc.file_path
        except ValueError as exc:
            db.rollback()
            return _render_treatment_builder(
                request=request,
                db=db,
                current_user=current_user,
                obj=obj,
                record=rec,
                payload=hydrate_treatment_payload(db, obj, rec),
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
            url=f"/objects/{object_id}/treatments/{rec.id}/print", status_code=303
        )
    if after_save == "draft":
        return RedirectResponse(
            url=f"/objects/{object_id}/treatments/{rec.id}/edit?msg=draft_saved",
            status_code=303,
        )
    return RedirectResponse(
        url=f"/objects/{object_id}?tab=treatment&msg=treatment_saved", status_code=303
    )


@router.post("/objects/{object_id}/treatments/{record_id}/approve")
def approve_treatment_route(
    object_id: int,
    record_id: int,
    approved_by: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_for_treatment(db, object_id)
    rec = _load_treatment_for_object(db, obj, record_id)
    try:
        approve_treatment_proposal(db, obj=obj, record=rec, approved_by=approved_by, user=current_user)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return RedirectResponse(
        url=f"/objects/{object_id}?tab=treatment&msg=treatment_approved",
        status_code=303,
    )


@router.post("/objects/{object_id}/treatments/upload-photo")
async def upload_treatment_photo_route(
    request: Request,
    object_id: int,
    file: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_for_treatment(db, object_id)
    valid_uploads = [u for u in file if u and (u.filename or "").strip()]
    if not valid_uploads:
        return JSONResponse({"uploaded": [], "errors": ["Please select at least one image file."]}, status_code=400)

    uploaded: list[dict] = []
    errors: list[str] = []
    for upload in valid_uploads:
        try:
            data_bytes = await read_upload_bounded(upload, MAX_IMAGE_BYTES, label="Image")
            record = add_object_image(
                db,
                request.app.state.config,
                obj=obj,
                filename=upload.filename or "image.png",
                content_type=upload.content_type,
                data_bytes=data_bytes,
                caption=None,
                make_primary=False,
                user=current_user,
            )
            ensure_image_preview(request.app.state.config, record.file_path)
            uploaded.append(
                {
                    "image_id": record.id,
                    "preview_url": f"/objects/{obj.id}/images/{record.id}/preview",
                    "full_url": f"/media/{record.file_path}",
                    "thumb_url": f"/media/{record.thumb_path}",
                    "w": record.width or 1200,
                    "h": record.height or 900,
                    "caption": record.caption or "",
                    "filename": record.original_filename,
                }
            )
        except ValueError as exc:
            errors.append(f"{upload.filename or 'Image'}: {exc}")

    return JSONResponse({"uploaded": uploaded, "errors": errors}, status_code=(200 if uploaded else 400))


@router.get("/objects/{object_id}/treatments/{record_id}/print", response_class=HTMLResponse)
def print_treatment_page(
    request: Request,
    object_id: int,
    record_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    obj = _load_object_for_treatment(db, object_id)
    rec = _load_treatment_for_object(db, obj, record_id)
    payload = hydrate_treatment_payload(db, obj, rec)
    return request.app.state.templates.TemplateResponse(
        request,
        "treatments/print.html",
        {
            "current_user": current_user,
            "obj": obj,
            "record": rec,
            "payload": payload,
            "linked_cr": db.get(ConditionReport, rec.condition_report_id)
            if rec.condition_report_id
            else None,
        },
    )


@router.post("/objects/{object_id}/treatments/{record_id}/delete")
def delete_treatment_route(
    object_id: int,
    record_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_for_treatment(db, object_id)
    rec = _load_treatment_for_object(db, obj, record_id)
    delete_treatment_record(db, obj=obj, record=rec, user=current_user)
    return RedirectResponse(
        url=f"/objects/{object_id}?tab=treatment&msg=treatment_deleted",
        status_code=303,
    )
