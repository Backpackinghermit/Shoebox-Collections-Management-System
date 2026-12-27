"""Condition Reports Builder, SVG Annotator upload, Print/PDF, and Upcoming Checks router."""

from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import CollectionObject, ConditionReport, User
from app.security import get_db, require_editor, require_user
from app.services.audit_service import log_audit_event
from app.services.condition_report_service import (
    build_default_report_data,
    delete_condition_report,
    hydrate_report_data,
    save_builder_condition_report,
    serialize_object_images,
)
from app.services.media_service import (
    MAX_IMAGE_BYTES,
    add_object_document_from_upload,
    add_object_image,
    ensure_image_preview,
    read_upload_bounded,
)
from app.services.object_service import COMPLETED_STATUS, DEFAULT_CONDITION_OPTIONS
from app.services.setup_service import get_setting, get_studio_profile, is_setup_completed

router = APIRouter()

CONDITION_PRIORITIES = ["Low", "Medium", "High"]


def _parse_date(raw: str | None) -> date | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"Invalid date '{s}'. Use YYYY-MM-DD.") from exc


def _is_latest_condition_report(db: Session, object_id: int, report: ConditionReport) -> bool:
    newest_id = db.execute(
        select(ConditionReport.id)
        .where(
            ConditionReport.object_id == object_id,
            ConditionReport.status != "draft",
        )
        .order_by(ConditionReport.checked_date.desc(), ConditionReport.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return newest_id is None or newest_id == report.id


def _load_object_for_report(db: Session, object_id: int) -> CollectionObject:
    obj = db.execute(
        select(CollectionObject)
        .where(CollectionObject.id == object_id)
        .options(
            selectinload(CollectionObject.client),
            selectinload(CollectionObject.images),
            selectinload(CollectionObject.condition_reports).selectinload(ConditionReport.documents),
        )
    ).scalar_one_or_none()
    if obj is None:
        raise HTTPException(status_code=404, detail="Object not found.")
    return obj


def _load_report_for_object(db: Session, obj: CollectionObject, report_id: int) -> ConditionReport:
    rep = db.execute(
        select(ConditionReport)
        .where(ConditionReport.id == report_id, ConditionReport.object_id == obj.id)
        .options(selectinload(ConditionReport.documents))
    ).scalar_one_or_none()
    if rep is None:
        raise HTTPException(status_code=404, detail="Condition report not found.")
    return rep


def _list_latest_scheduled_condition_checks(db: Session) -> list[ConditionReport]:
    """Return active objects whose latest non-draft condition report schedules a next check."""
    reports = list(
        db.execute(
            select(ConditionReport)
            .where(ConditionReport.status != "draft")
            .options(selectinload(ConditionReport.obj))
            .order_by(ConditionReport.checked_date.asc(), ConditionReport.id.asc())
        )
        .scalars()
        .all()
    )
    latest_by_obj: dict[int, ConditionReport] = {}
    for rep in reports:
        if rep.obj is None or rep.obj.status == COMPLETED_STATUS:
            continue
        prev = latest_by_obj.get(rep.object_id)
        if prev is None or rep.checked_date > prev.checked_date or (
            rep.checked_date == prev.checked_date and rep.id > prev.id
        ):
            latest_by_obj[rep.object_id] = rep

    return sorted(
        (r for r in latest_by_obj.values() if r.next_check_date is not None),
        key=lambda r: (r.next_check_date or date.max, r.object_id),
    )


def _render_builder_page(
    *,
    request: Request,
    db: Session,
    current_user: User,
    obj: CollectionObject,
    report: ConditionReport | None,
    report_data: dict,
    flash_message: str = "",
    error_message: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    studio = get_studio_profile(db)
    condition_options = list(DEFAULT_CONDITION_OPTIONS)
    current_cond = report.overall_condition if report is not None else (obj.condition or "Good")
    if current_cond and current_cond not in condition_options:
        condition_options.append(current_cond)

    return request.app.state.templates.TemplateResponse(
        request,
        "condition_reports/builder.html",
        {
            "current_user": current_user,
            "institution_name": studio["institution_name"],
            "active_tab": "completed" if obj.status == COMPLETED_STATUS else "objects",
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
            "obj": obj,
            "report": report,
            "report_data": report_data,
            "object_images": serialize_object_images(obj),
            "condition_options": condition_options,
            "current_condition": current_cond,
            "priorities": CONDITION_PRIORITIES,
            "studio": studio,
            "flash_message": flash_message,
            "error_message": error_message,
        },
        status_code=status_code,
    )


@router.get("/objects/{object_id}/condition-reports/builder", response_class=HTMLResponse)
def new_condition_report_builder_page(
    request: Request,
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    obj = _load_object_for_report(db, object_id)
    report_data = build_default_report_data(db, obj, current_user.display_name)
    return _render_builder_page(
        request=request,
        db=db,
        current_user=current_user,
        obj=obj,
        report=None,
        report_data=report_data,
    )


@router.post("/objects/{object_id}/condition-reports/builder")
async def create_condition_report_builder_route(
    request: Request,
    object_id: int,
    report_data_json: str = Form(...),
    title: str = Form("Condition Report"),
    overall_condition: str = Form("Good"),
    priority: str = Form("Low"),
    next_check_date: str = Form(""),
    needs_conservation: str | None = Form(None),
    status: str = Form("final"),
    after_save: str = Form("finish"),
    attachment: UploadFile | None = File(None),
    attachment_title: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_for_report(db, object_id)
    effective_status = "draft" if after_save == "draft" else status
    try:
        rep = save_builder_condition_report(
            db,
            obj=obj,
            report=None,
            report_data_json=report_data_json,
            title=title,
            overall_condition=overall_condition,
            priority=priority,
            next_check_date_raw=next_check_date,
            needs_conservation=(needs_conservation == "true"),
            status=effective_status,
            user=current_user,
        )
    except ValueError as exc:
        db.rollback()
        fallback_data = build_default_report_data(db, obj, current_user.display_name)
        return _render_builder_page(
            request=request,
            db=db,
            current_user=current_user,
            obj=obj,
            report=None,
            report_data=fallback_data,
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
                or f"{rep.report_number or 'Condition report'} ({rep.checked_date.isoformat()})",
                doc_type="Condition report",
                condition_report_id=rep.id,
                user=current_user,
                auto_commit=False,
            )
            saved_doc_path = request.app.state.config.media_dir / doc.file_path
        except ValueError as exc:
            db.rollback()
            fallback_data = build_default_report_data(db, obj, current_user.display_name)
            return _render_builder_page(
                request=request,
                db=db,
                current_user=current_user,
                obj=obj,
                report=None,
                report_data=fallback_data,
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
            url=f"/objects/{object_id}/condition-reports/{rep.id}/print", status_code=303
        )
    if after_save == "draft":
        return RedirectResponse(
            url=f"/objects/{object_id}/condition-reports/{rep.id}/edit?msg=draft_saved",
            status_code=303,
        )
    return RedirectResponse(url=f"/objects/{object_id}?tab=condition&msg=saved", status_code=303)


@router.get("/objects/{object_id}/condition-reports/{report_id}/edit", response_class=HTMLResponse)
def edit_condition_report_builder_page(
    request: Request,
    object_id: int,
    report_id: int,
    msg: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    obj = _load_object_for_report(db, object_id)
    rep = _load_report_for_object(db, obj, report_id)
    report_data = hydrate_report_data(db, obj, rep)
    flash_map = {
        "draft_saved": "Draft saved.",
        "saved": "Condition report saved.",
    }
    return _render_builder_page(
        request=request,
        db=db,
        current_user=current_user,
        obj=obj,
        report=rep,
        report_data=report_data,
        flash_message=flash_map.get(msg, ""),
    )


@router.post("/objects/{object_id}/condition-reports/{report_id}/edit")
async def update_condition_report_builder_route(
    request: Request,
    object_id: int,
    report_id: int,
    report_data_json: str = Form(...),
    title: str = Form("Condition Report"),
    overall_condition: str = Form("Good"),
    priority: str = Form("Low"),
    next_check_date: str = Form(""),
    needs_conservation: str | None = Form(None),
    status: str = Form("final"),
    after_save: str = Form("finish"),
    attachment: UploadFile | None = File(None),
    attachment_title: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_for_report(db, object_id)
    rep = _load_report_for_object(db, obj, report_id)
    effective_status = "draft" if after_save == "draft" else status
    try:
        save_builder_condition_report(
            db,
            obj=obj,
            report=rep,
            report_data_json=report_data_json,
            title=title,
            overall_condition=overall_condition,
            priority=priority,
            next_check_date_raw=next_check_date,
            needs_conservation=(needs_conservation == "true"),
            status=effective_status,
            user=current_user,
        )
    except ValueError as exc:
        db.rollback()
        return _render_builder_page(
            request=request,
            db=db,
            current_user=current_user,
            obj=obj,
            report=rep,
            report_data=hydrate_report_data(db, obj, rep),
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
                or f"{rep.report_number or 'Condition report'} ({rep.checked_date.isoformat()})",
                doc_type="Condition report",
                condition_report_id=rep.id,
                user=current_user,
                auto_commit=False,
            )
            saved_doc_path = request.app.state.config.media_dir / doc.file_path
        except ValueError as exc:
            db.rollback()
            return _render_builder_page(
                request=request,
                db=db,
                current_user=current_user,
                obj=obj,
                report=rep,
                report_data=hydrate_report_data(db, obj, rep),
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
            url=f"/objects/{object_id}/condition-reports/{rep.id}/print", status_code=303
        )
    if after_save == "draft":
        return RedirectResponse(
            url=f"/objects/{object_id}/condition-reports/{rep.id}/edit?msg=draft_saved",
            status_code=303,
        )
    return RedirectResponse(url=f"/objects/{object_id}?tab=condition&msg=saved", status_code=303)


@router.post("/objects/{object_id}/condition-reports/upload-photo")
async def upload_condition_report_photo_route(
    request: Request,
    object_id: int,
    file: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_for_report(db, object_id)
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

    status_code = 200 if uploaded else 400
    return JSONResponse({"uploaded": uploaded, "errors": errors}, status_code=status_code)


@router.get("/objects/{object_id}/condition-reports/{report_id}/print", response_class=HTMLResponse)
def print_condition_report_page(
    request: Request,
    object_id: int,
    report_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    obj = _load_object_for_report(db, object_id)
    rep = _load_report_for_object(db, obj, report_id)
    report_data = hydrate_report_data(db, obj, rep)
    return request.app.state.templates.TemplateResponse(
        request,
        "condition_reports/print.html",
        {
            "current_user": current_user,
            "obj": obj,
            "report": rep,
            "report_data": report_data,
        },
    )


@router.post("/objects/{object_id}/condition-reports/{report_id}/delete")
def delete_condition_report_route(
    object_id: int,
    report_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_for_report(db, object_id)
    rep = _load_report_for_object(db, obj, report_id)
    delete_condition_report(db, obj=obj, report=rep, user=current_user)
    return RedirectResponse(
        url=f"/objects/{object_id}?tab=condition&msg=report_deleted",
        status_code=303,
    )


@router.post("/objects/{object_id}/condition-reports/new")
async def add_condition_report_route(
    request: Request,
    object_id: int,
    checked_date: str = Form(""),
    overall_condition: str = Form(...),
    examiner: str = Form(""),
    summary_notes: str = Form(""),
    recommended_actions: str = Form(""),
    priority: str = Form("Low"),
    next_check_date: str = Form(""),
    needs_conservation: str | None = Form(None),
    attachment: UploadFile | None = File(None),
    attachment_title: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = db.get(CollectionObject, object_id)
    if obj is None:
        raise HTTPException(status_code=404, detail="Object not found.")
    try:
        chk_dt = _parse_date(checked_date) or date.today()
        nxt_dt = _parse_date(next_check_date)
    except ValueError as exc:
        return RedirectResponse(
            url=f"/objects/{object_id}?tab=condition&{urlencode({'err': str(exc)})}",
            status_code=303,
        )

    rep = ConditionReport(
        object_id=obj.id,
        title="Condition Report",
        status="final",
        checked_date=chk_dt,
        overall_condition=overall_condition.strip()[:80],
        examiner=(examiner.strip()[:160] or current_user.display_name),
        summary_notes=summary_notes.strip() or None,
        recommended_actions=recommended_actions.strip() or None,
        priority=(priority.strip()[:40] or "Low"),
        next_check_date=nxt_dt,
        created_by=current_user.id,
    )
    db.add(rep)
    db.flush()
    # Keep the object's current condition fields in sync only when this is the latest report by date
    if _is_latest_condition_report(db, obj.id, rep):
        obj.condition = rep.overall_condition
        if rep.summary_notes:
            obj.condition_notes = rep.summary_notes
        obj.needs_conservation = (needs_conservation == "true")
    obj.version += 1
    obj.updated_by = current_user.id

    log_audit_event(
        db,
        user=current_user,
        entity_type="object",
        entity_id=obj.id,
        action="update",
        summary=f"Logged condition report ({rep.overall_condition}) on {obj.accession_number}",
    )

    saved_doc_path = None
    if attachment is not None and (attachment.filename or "").strip():
        try:
            doc = await add_object_document_from_upload(
                db,
                request.app.state.config,
                obj=obj,
                upload_file=attachment,
                title=(attachment_title or "").strip() or f"Condition report ({chk_dt.isoformat()})",
                doc_type="Condition report",
                condition_report_id=rep.id,
                user=current_user,
                auto_commit=False,
            )
            saved_doc_path = request.app.state.config.media_dir / doc.file_path
        except ValueError as exc:
            db.rollback()
            return RedirectResponse(
                url=f"/objects/{object_id}?tab=condition&{urlencode({'err': str(exc)})}",
                status_code=303,
            )

    try:
        db.commit()
    except Exception:
        db.rollback()
        if saved_doc_path is not None:
            saved_doc_path.unlink(missing_ok=True)
        raise
    return RedirectResponse(url=f"/objects/{object_id}?tab=condition&msg=saved", status_code=303)


@router.get("/condition-checks", response_class=HTMLResponse)
def upcoming_condition_checks_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    today = date.today()
    soon_cutoff = today + timedelta(days=30)
    items = _list_latest_scheduled_condition_checks(db)
    overdue_count = sum(1 for r in items if r.next_check_date and r.next_check_date < today)
    due_soon_count = sum(
        1 for r in items if r.next_check_date and today <= r.next_check_date <= soon_cutoff
    )

    return request.app.state.templates.TemplateResponse(
        request,
        "condition_checks/index.html",
        {
            "current_user": current_user,
            "institution_name": get_setting(db, "institution_name", "Collections"),
            "active_tab": "condition_checks",
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
            "checks": items,
            "today": today,
            "overdue_count": overdue_count,
            "due_soon_count": due_soon_count,
        },
    )


@router.get("/condition-checks/export.ics")
def export_condition_checks_ics(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    reports = _list_latest_scheduled_condition_checks(db)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Collections Database//Condition Checks//EN",
    ]
    for rep in reports:
        if rep.obj is None or rep.next_check_date is None or rep.obj.status == COMPLETED_STATUS:
            continue
        dt_str = rep.next_check_date.strftime("%Y%m%d")
        summary = f"Condition check: {rep.obj.accession_number} - {rep.obj.title}".replace("\n", " ")
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:cond-check-{rep.id}@collections-db.local",
                f"DTSTART;VALUE=DATE:{dt_str}",
                f"SUMMARY:{summary}",
                f"DESCRIPTION:Priority: {rep.priority}. Last condition: {rep.overall_condition}.",
                "END:VEVENT",
            ]
        )
    lines.append("END:VCALENDAR")
    ics_text = "\r\n".join(lines) + "\r\n"
    return Response(
        content=ics_text,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="condition_checks.ics"'},
    )
