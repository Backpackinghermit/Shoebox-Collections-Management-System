"""First-run setup wizard router."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.modules import MODULE_PRESETS, OPTIONAL_MODULES
from app.security import create_user_session, get_db
from app.services.backup_service import browse_host_directories, pick_native_directory
from app.services.network_service import get_network_panel_context
from app.services.setup_service import complete_initial_setup, is_setup_completed

router = APIRouter()


@router.post("/setup/fs/pick")
def setup_pick_native_folder(
    request: Request,
    path: str = Form(""),
    db: Session = Depends(get_db),
):
    if is_setup_completed(db):
        raise HTTPException(status_code=403, detail="Setup already completed.")
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        return {"supported": False, "cancelled": False, "path": None}
    return pick_native_directory(initial_dir=path, title="Choose backup folder")


@router.get("/setup/fs/browse")
def setup_browse_folders(
    request: Request,
    path: str = "",
    db: Session = Depends(get_db),
):
    if is_setup_completed(db):
        raise HTTPException(status_code=403, detail="Setup already completed.")
    return browse_host_directories(request.app.state.config, path_raw=path)


@router.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request, db: Session = Depends(get_db)):
    if is_setup_completed(db):
        return RedirectResponse(url="/", status_code=303)
    return request.app.state.templates.TemplateResponse(
        request,
        "setup.html",
        {
            "current_user": None,
            "error": None,
            "form": {},
            "default_backup_dir": str(request.app.state.config.backups_dir),
            "optional_modules": list(OPTIONAL_MODULES.values()),
            "module_presets": MODULE_PRESETS,
            "network_info": get_network_panel_context(db, request.app.state.config),
        },
    )


@router.post("/setup", response_class=HTMLResponse)
def setup_submit(
    request: Request,
    institution_name: str = Form(...),
    admin_username: str = Form(...),
    admin_display_name: str = Form(...),
    admin_password: str = Form(...),
    enable_exhibitions: str | None = Form(None),
    enable_loans: str | None = Form(None),
    enable_accessions: str | None = Form(None),
    enable_condition_reports: str | None = Form(None),
    enable_vocabularies: str | None = Form(None),
    backup_frequency: str = Form("daily"),
    backup_dir: str | None = Form(None),
    start_action: str = Form("empty"),
    db: Session = Depends(get_db),
):
    if is_setup_completed(db):
        return RedirectResponse(url="/", status_code=303)

    def _render_error(msg: str):
        return request.app.state.templates.TemplateResponse(
            request,
            "setup.html",
            {
                "current_user": None,
                "error": msg,
                "form": {
                    "institution_name": institution_name,
                    "admin_username": admin_username,
                    "admin_display_name": admin_display_name,
                    "backup_dir": (backup_dir or "").strip(),
                    "backup_frequency": backup_frequency,
                    "start_action": start_action,
                    "enabled_modules": {
                        "exhibitions": enable_exhibitions == "true",
                        "loans": enable_loans == "true",
                        "accessions": enable_accessions == "true",
                        "condition_reports": enable_condition_reports == "true",
                        "vocabularies": enable_vocabularies == "true",
                    },
                },
                "default_backup_dir": str(request.app.state.config.backups_dir),
                "optional_modules": list(OPTIONAL_MODULES.values()),
                "module_presets": MODULE_PRESETS,
                "network_info": get_network_panel_context(db, request.app.state.config),
            },
            status_code=400,
        )

    if len(admin_password) < 8 or not admin_username.strip():
        return _render_error("Please enter a username and a password of at least 8 characters.")

    config = request.app.state.config
    try:
        admin = complete_initial_setup(
            db,
            config,
            institution_name=institution_name,
            admin_username=admin_username,
            admin_display_name=admin_display_name,
            admin_password=admin_password,
            enable_exhibitions=enable_exhibitions == "true",
            enable_loans=enable_loans == "true",
            enable_accessions=enable_accessions == "true",
            enable_condition_reports=enable_condition_reports == "true",
            enable_vocabularies=enable_vocabularies == "true",
            backup_frequency=backup_frequency,
            backup_dir=(backup_dir or "").strip() or None,
        )
    except ValueError as exc:
        db.rollback()
        return _render_error(str(exc))

    token = create_user_session(
        db,
        admin,
        max_age_seconds=config.session_max_age_seconds,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    if start_action == "import_spreadsheet":
        next_url = "/settings/import-export"
    elif start_action == "restore_backup":
        next_url = "/settings/backup#restore-section"
    else:
        next_url = "/"

    response = RedirectResponse(url=next_url, status_code=303)
    response.set_cookie(
        key=config.session_cookie_name,
        value=token,
        max_age=config.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return response
