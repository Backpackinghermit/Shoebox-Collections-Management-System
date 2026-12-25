"""Optional Condition History & Upcoming Checks module router (/condition-checks + .ics export)."""

from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import CollectionObject, ConditionReport, User
from app.modules import get_enabled_modules, is_module_enabled
from app.security import get_db, require_editor, require_user
from app.services.audit_service import log_audit_event
from app.services.media_service import add_object_document_from_upload
from app.services.setup_service import get_setting, is_setup_completed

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
        .where(ConditionReport.object_id == object_id)
        .order_by(ConditionReport.checked_date.desc(), ConditionReport.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return newest_id is None or newest_id == report.id


def _list_latest_scheduled_condition_checks(db: Session) -> list[ConditionReport]:
    """Return active objects whose latest condition report (by checked_date, id) schedules a next check."""
    reports = list(
        db.execute(
            select(ConditionReport)
            .options(selectinload(ConditionReport.obj))
            .order_by(ConditionReport.checked_date.asc(), ConditionReport.id.asc())
        )
        .scalars()
        .all()
    )
    latest_by_obj: dict[int, ConditionReport] = {}
    for rep in reports:
        if rep.obj is None or rep.obj.status == "Deaccessioned":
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
    if not is_module_enabled(db, "condition_reports"):
        raise HTTPException(status_code=404, detail="Condition History module is currently disabled.")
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
    if not is_module_enabled(db, "condition_reports"):
        raise HTTPException(status_code=404, detail="Condition History module is currently disabled.")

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
            "enabled_modules": get_enabled_modules(db),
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
    if not is_module_enabled(db, "condition_reports"):
        raise HTTPException(status_code=404, detail="Condition History module is currently disabled.")

    reports = _list_latest_scheduled_condition_checks(db)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Collections Database//Condition Checks//EN",
    ]
    for rep in reports:
        if rep.obj is None or rep.next_check_date is None or rep.obj.status == "Deaccessioned":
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
