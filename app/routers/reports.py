"""Reports router: lists registered reports and outputs streaming CSV or printable HTML."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.models import User
from app.modules import get_enabled_modules
from app.security import get_db, require_user
from app.services.report_service import (
    REPORT_REGISTRY,
    list_registered_reports,
    stream_report_csv,
)
from app.services.setup_service import get_setting

router = APIRouter()


@router.get("/reports", response_class=HTMLResponse)
def reports_index_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    return request.app.state.templates.TemplateResponse(
        request,
        "reports/index.html",
        {
            "current_user": current_user,
            "institution_name": get_setting(db, "institution_name", "Collections"),
            "enabled_modules": get_enabled_modules(db),
            "active_tab": "",
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
            "reports": list_registered_reports(db),
        },
    )


@router.get("/reports/{report_id}/run")
def run_report_route(
    report_id: str,
    request: Request,
    format: str = "html",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    defn = REPORT_REGISTRY.get(report_id)
    if defn is None:
        raise HTTPException(status_code=404, detail="Report not found.")

    params = {p.name: str(request.query_params.get(p.name, p.default)) for p in defn.params}
    headers, rows_iter = defn.run_fn(db, params)

    if format.lower() == "csv":
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
        filename = f"{defn.id}_{ts}.csv"
        return StreamingResponse(
            stream_report_csv(headers, rows_iter),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    rows_list = list(rows_iter)
    return request.app.state.templates.TemplateResponse(
        request,
        "reports/print.html",
        {
            "current_user": current_user,
            "institution_name": get_setting(db, "institution_name", "Collections"),
            "report": defn,
            "headers": headers,
            "rows": rows_list,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        },
    )
