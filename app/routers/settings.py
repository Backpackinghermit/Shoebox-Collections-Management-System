"""Admin settings router: General & Network, Users, Fields & Locations, Features, and Backup & Restore."""

from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from starlette.background import BackgroundTask
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import User
from app.modules import MODULE_PRESETS, detect_active_preset, get_enabled_modules
from app.security import create_user_session, get_db, require_admin
from app.services.audit_service import log_audit_event
from app.services.backup_service import (
    MAX_RESTORE_UNCOMPRESSED_BYTES,
    browse_host_directories,
    clear_backup_error,
    create_backup_file_for_download,
    create_backup_to_folder,
    ensure_staging_parent,
    list_folder_backups,
    pick_native_directory,
    resolve_configured_backup_dir,
    restore_from_backup_archive,
)
from app.services.location_service import (
    create_location,
    delete_unused_location,
    list_active_locations,
    list_all_locations_with_usage,
    update_location,
)
from app.services.network_service import ensure_self_signed_cert, get_network_panel_context
from app.services.object_service import (
    create_custom_field_definition,
    list_deaccessioned_objects,
    update_object_status_inline,
)
from app.services.settings_service import (
    apply_feature_preset,
    create_user_account,
    delete_custom_field_definition,
    erase_module_data_with_backup,
    list_custom_fields_with_usage,
    list_feature_rows_for_settings,
    list_users,
    reorder_custom_field_definition,
    reset_user_password,
    toggle_feature_module,
    update_backup_schedule_settings,
    update_custom_field_definition,
    update_general_and_network_settings,
    update_user_account,
)
from app.services.setup_service import get_setting, is_setup_completed
from app.services.windows_service import (
    disable_windows_background_service,
    enable_windows_background_service,
    get_windows_service_status,
)

router = APIRouter()

_SAFE_BACKUP_FILENAME_RE = re.compile(r"^collections_[A-Za-z0-9_.-]+\.zip$")

SETTINGS_MESSAGES: dict[str, str] = {
    "general_saved": "General and network settings saved.",
    "general_restart": "Settings saved. Restart the application for network bind, port, or HTTPS changes to take effect.",
    "cert_generated": "Self-signed HTTPS certificate generated in your collection data folder.",
    "user_created": "User account created.",
    "user_updated": "User account updated.",
    "password_reset": "Password reset and active sessions refreshed.",
    "field_created": "Custom field created.",
    "field_updated": "Custom field updated.",
    "field_reordered": "Custom field order updated.",
    "field_deleted": "Custom field deleted.",
    "location_created": "Location added to hierarchy.",
    "location_updated": "Location updated.",
    "location_deleted": "Unused location deleted.",
    "feature_toggled": "Feature visibility updated. Stored records and backups remain intact.",
    "preset_applied": "Feature preset applied. Hidden module records and backups remain intact.",
    "module_erased": "Automatic safety backup created and module records permanently erased.",
    "schedule_saved": "Backup schedule and retention settings saved.",
    "folder_backup_done": "Backup archive saved to your configured backup folder.",
    "restored": "Collection database and media files restored from backup archive.",
    "obj_restored": "Object restored to the active collection (In storage).",
    "deleted": "Object permanently deleted.",
    "service_enabled": "Always-on background service enabled and Windows Firewall rule added. Network sharing is on and the background server is starting automatically.",
    "service_disabled": "Always-on background service and Windows Firewall rule removed. Shoebox will now run only when you open it.",
}


def _base_settings_ctx(
    db: Session,
    current_user: User,
    *,
    section: str,
    msg: str = "",
    err: str = "",
) -> dict[str, Any]:
    return {
        "current_user": current_user,
        "institution_name": get_setting(db, "institution_name", "Collections"),
        "enabled_modules": get_enabled_modules(db),
        "hide_tabs": True,
        "settings_section": section,
        "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
        "flash_message": SETTINGS_MESSAGES.get(msg, ""),
        "error_message": err or None,
    }


def _redirect_with_error(base_path: str, exc: Exception) -> RedirectResponse:
    qs = urlencode({"err": str(exc)})
    return RedirectResponse(url=f"{base_path}?{qs}", status_code=303)


# ---------------------------------------------------------------------------
# 1. General & Network Access (/settings)
# ---------------------------------------------------------------------------


@router.get("/settings", response_class=HTMLResponse)
def settings_general_page(
    request: Request,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    net_ctx = get_network_panel_context(db, request.app.state.config)
    return request.app.state.templates.TemplateResponse(
        request,
        "settings/index.html",
        {
            **_base_settings_ctx(db, current_user, section="general", msg=msg, err=err),
            "net": net_ctx,
            "win_service": get_windows_service_status(),
            "backup_frequency": get_setting(db, "backup_frequency", "daily"),
        },
    )


@router.post("/settings/general")
def save_general_settings_route(
    request: Request,
    institution_name: str = Form(...),
    lan_enabled: str | None = Form(None),
    port: int = Form(8000),
    preferred_lan_ip: str = Form(""),
    https_enabled: str | None = Form(None),
    allowed_hosts: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        res = update_general_and_network_settings(
            db,
            request.app.state.config,
            institution_name=institution_name,
            lan_enabled=(lan_enabled == "true"),
            port=port,
            preferred_lan_ip=preferred_lan_ip,
            https_enabled=(https_enabled == "true"),
            allowed_hosts=allowed_hosts,
            actor=current_user,
        )
    except ValueError as exc:
        return _redirect_with_error("/settings", exc)

    msg_key = "general_restart" if res["restart_needed"] else "general_saved"
    return RedirectResponse(url=f"/settings?msg={msg_key}", status_code=303)


@router.post("/settings/https/regenerate")
def regenerate_https_cert_route(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    inst_name = get_setting(db, "institution_name", "Collections Database")
    cert_info = ensure_self_signed_cert(
        request.app.state.config,
        institution_name=inst_name,
        force_regenerate=True,
    )
    log_audit_event(
        db,
        user=current_user,
        entity_type="settings",
        entity_id="https_certificate",
        action="update",
        summary=f"Generated self-signed HTTPS certificate (expires {cert_info['expires_label']})",
    )
    db.commit()
    return RedirectResponse(url="/settings?msg=cert_generated", status_code=303)


@router.post("/settings/service/enable")
def enable_windows_service_route(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        enable_windows_background_service(db, request.app.state.config, actor=current_user)
    except (ValueError, PermissionError, RuntimeError) as exc:
        return _redirect_with_error("/settings", exc)
    return RedirectResponse(url="/settings?msg=service_enabled", status_code=303)


@router.post("/settings/service/disable")
def disable_windows_service_route(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        disable_windows_background_service(db, request.app.state.config, actor=current_user)
    except (ValueError, PermissionError, RuntimeError) as exc:
        return _redirect_with_error("/settings", exc)
    return RedirectResponse(url="/settings?msg=service_disabled", status_code=303)


# ---------------------------------------------------------------------------
# 2. Users & Permissions (/settings/users)
# ---------------------------------------------------------------------------


@router.get("/settings/users", response_class=HTMLResponse)
def settings_users_page(
    request: Request,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    return request.app.state.templates.TemplateResponse(
        request,
        "settings/users.html",
        {
            **_base_settings_ctx(db, current_user, section="users", msg=msg, err=err),
            "users": list_users(db),
        },
    )


@router.post("/settings/users/create")
def create_user_route(
    username: str = Form(...),
    display_name: str = Form(...),
    email: str = Form(""),
    role: str = Form("user"),
    password: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        create_user_account(
            db,
            username=username,
            display_name=display_name,
            email=email,
            role=role,
            password=password,
            actor=current_user,
        )
    except ValueError as exc:
        return _redirect_with_error("/settings/users", exc)
    return RedirectResponse(url="/settings/users?msg=user_created", status_code=303)


@router.post("/settings/users/{user_id}/update")
def update_user_route(
    user_id: int,
    display_name: str = Form(...),
    email: str = Form(""),
    role: str = Form("user"),
    is_active: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        update_user_account(
            db,
            target_user_id=user_id,
            display_name=display_name,
            email=email,
            role=role,
            is_active=(is_active == "true"),
            actor=current_user,
        )
    except (LookupError, ValueError) as exc:
        return _redirect_with_error("/settings/users", exc)
    return RedirectResponse(url="/settings/users?msg=user_updated", status_code=303)


@router.post("/settings/users/{user_id}/reset-password")
def reset_user_password_route(
    request: Request,
    user_id: int,
    new_password: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        target = reset_user_password(
            db,
            target_user_id=user_id,
            new_password=new_password,
            actor=current_user,
        )
    except (LookupError, ValueError) as exc:
        return _redirect_with_error("/settings/users", exc)
    response = RedirectResponse(url="/settings/users?msg=password_reset", status_code=303)
    if target.id == current_user.id:
        config = request.app.state.config
        new_token = create_user_session(
            db,
            target,
            max_age_seconds=config.session_max_age_seconds,
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        )
        response.set_cookie(
            key=config.session_cookie_name,
            value=new_token,
            max_age=config.session_max_age_seconds,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
    return response


# ---------------------------------------------------------------------------
# 3. Fields & Columns (/settings/fields) & Managed Locations (/settings/locations)
# ---------------------------------------------------------------------------


@router.get("/settings/fields", response_class=HTMLResponse)
def settings_fields_and_locations_page(
    request: Request,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    return request.app.state.templates.TemplateResponse(
        request,
        "settings/fields.html",
        {
            **_base_settings_ctx(db, current_user, section="fields", msg=msg, err=err),
            "custom_fields": list_custom_fields_with_usage(db),
        },
    )


@router.get("/settings/locations", response_class=HTMLResponse)
def settings_locations_page(
    request: Request,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    return request.app.state.templates.TemplateResponse(
        request,
        "settings/locations.html",
        {
            **_base_settings_ctx(db, current_user, section="locations", msg=msg, err=err),
            "locations_usage": list_all_locations_with_usage(db),
            "active_locations": list_active_locations(db),
        },
    )


@router.post("/settings/fields/custom/create")
def create_custom_field_settings_route(
    label: str = Form(...),
    field_type: str = Form("text"),
    choices_raw: str = Form(""),
    show_in_table: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        create_custom_field_definition(
            db,
            label=label,
            field_type=field_type,
            choices_raw=choices_raw,
            show_in_table=(show_in_table == "true"),
            user=current_user,
        )
    except ValueError as exc:
        return _redirect_with_error("/settings/fields", exc)
    return RedirectResponse(url="/settings/fields?msg=field_created", status_code=303)


@router.post("/settings/fields/custom/{field_id}/update")
def update_custom_field_settings_route(
    field_id: int,
    label: str = Form(...),
    choices_raw: str = Form(""),
    show_in_table: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        update_custom_field_definition(
            db,
            field_id=field_id,
            label=label,
            choices_raw=choices_raw,
            show_in_table=(show_in_table == "true"),
            actor=current_user,
        )
    except (LookupError, ValueError) as exc:
        return _redirect_with_error("/settings/fields", exc)
    return RedirectResponse(url="/settings/fields?msg=field_updated", status_code=303)


@router.post("/settings/fields/custom/{field_id}/reorder")
def reorder_custom_field_settings_route(
    field_id: int,
    direction: str = Form("up"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        reorder_custom_field_definition(db, field_id=field_id, direction=direction, actor=current_user)
    except LookupError as exc:
        return _redirect_with_error("/settings/fields", exc)
    return RedirectResponse(url="/settings/fields?msg=field_reordered", status_code=303)


@router.post("/settings/fields/custom/{field_id}/delete")
def delete_custom_field_settings_route(
    field_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        delete_custom_field_definition(db, field_id=field_id, actor=current_user)
    except LookupError as exc:
        return _redirect_with_error("/settings/fields", exc)
    return RedirectResponse(url="/settings/fields?msg=field_deleted", status_code=303)


@router.post("/settings/locations/create")
@router.post("/settings/fields/locations/create")
def create_location_settings_route(
    name: str = Form(...),
    parent_id: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    pid = int(parent_id) if parent_id.strip().isdigit() else None
    try:
        create_location(db, name=name, parent_id=pid, notes=notes, user=current_user)
    except ValueError as exc:
        return _redirect_with_error("/settings/locations", exc)
    return RedirectResponse(url="/settings/locations?msg=location_created", status_code=303)


@router.post("/settings/locations/{location_id}/update")
@router.post("/settings/fields/locations/{location_id}/update")
def update_location_settings_route(
    location_id: int,
    name: str = Form(...),
    parent_id: str = Form(""),
    notes: str = Form(""),
    is_active: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    pid = int(parent_id) if parent_id.strip().isdigit() else None
    try:
        update_location(
            db,
            location_id=location_id,
            name=name,
            parent_id=pid,
            notes=notes,
            is_active=(is_active == "true"),
            user=current_user,
        )
    except (LookupError, ValueError) as exc:
        return _redirect_with_error("/settings/locations", exc)
    return RedirectResponse(url="/settings/locations?msg=location_updated", status_code=303)


@router.post("/settings/locations/{location_id}/delete")
@router.post("/settings/fields/locations/{location_id}/delete")
def delete_location_settings_route(
    location_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        delete_unused_location(db, location_id=location_id, user=current_user)
    except (LookupError, ValueError) as exc:
        return _redirect_with_error("/settings/locations", exc)
    return RedirectResponse(url="/settings/locations?msg=location_deleted", status_code=303)


# ---------------------------------------------------------------------------
# 4. Features (Module Visibility Toggles & Advanced Erase) (/settings/features)
# ---------------------------------------------------------------------------


@router.get("/settings/features", response_class=HTMLResponse)
def settings_features_page(
    request: Request,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    base_ctx = _base_settings_ctx(db, current_user, section="features", msg=msg, err=err)
    active_preset = detect_active_preset(base_ctx["enabled_modules"], MODULE_PRESETS)
    return request.app.state.templates.TemplateResponse(
        request,
        "settings/features.html",
        {
            **base_ctx,
            "feature_rows": list_feature_rows_for_settings(db),
            "module_presets": MODULE_PRESETS,
            "active_preset": active_preset,
        },
    )


@router.post("/settings/features/preset/{preset_key}")
def apply_feature_preset_route(
    preset_key: str,
    acknowledge_warnings: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        apply_feature_preset(
            db,
            preset_key=preset_key,
            acknowledge_warnings=(acknowledge_warnings == "true"),
            actor=current_user,
        )
    except (LookupError, ValueError) as exc:
        return _redirect_with_error("/settings/features", exc)
    return RedirectResponse(url="/settings/features?msg=preset_applied", status_code=303)


@router.post("/settings/features/{module_key}/toggle")
def toggle_feature_route(
    module_key: str,
    enabled: str = Form("false"),
    acknowledge_warnings: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        toggle_feature_module(
            db,
            module_key=module_key,
            enabled=(enabled.lower() == "true"),
            acknowledge_warnings=(acknowledge_warnings == "true"),
            actor=current_user,
        )
    except (LookupError, ValueError) as exc:
        return _redirect_with_error("/settings/features", exc)
    return RedirectResponse(url="/settings/features?msg=feature_toggled", status_code=303)


@router.post("/settings/features/{module_key}/erase")
def erase_feature_module_data_route(
    request: Request,
    module_key: str,
    confirmation_text: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        erase_module_data_with_backup(
            db,
            request.app.state.config,
            module_key=module_key,
            confirmation_text=confirmation_text,
            actor=current_user,
        )
    except (LookupError, ValueError) as exc:
        return _redirect_with_error("/settings/features", exc)
    return RedirectResponse(url="/settings/features?msg=module_erased", status_code=303)


# ---------------------------------------------------------------------------
# 5. Backup & Restore (/settings/backup)
# ---------------------------------------------------------------------------


@router.get("/settings/fs/browse")
def browse_backup_folders_route(
    request: Request,
    path: str = "",
    current_user: User = Depends(require_admin),
):
    """Return host directories and mounted external drives for the backup folder picker."""
    return browse_host_directories(request.app.state.config, path_raw=path)


@router.get("/settings/deaccessioned", response_class=HTMLResponse)
def settings_deaccessioned_page(
    request: Request,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    return request.app.state.templates.TemplateResponse(
        request,
        "settings/deaccessioned.html",
        {
            **_base_settings_ctx(db, current_user, section="deaccessioned", msg=msg, err=err),
            "deaccessioned_objects": list_deaccessioned_objects(db),
        },
    )


@router.post("/settings/deaccessioned/{object_id}/restore")
def restore_deaccessioned_object_route(
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        update_object_status_inline(db, object_id=object_id, new_status="In storage", user=current_user)
    except (LookupError, ValueError) as exc:
        return _redirect_with_error("/settings/deaccessioned", exc)
    return RedirectResponse(url="/settings/deaccessioned?msg=obj_restored", status_code=303)


@router.post("/settings/fs/pick")
def settings_pick_native_folder(
    request: Request,
    path: str = Form(""),
    current_user: User = Depends(require_admin),
):
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        return {"supported": False, "cancelled": False, "path": None}
    return pick_native_directory(initial_dir=path, title="Choose backup folder")


@router.get("/settings/backup", response_class=HTMLResponse)
def settings_backup_page(
    request: Request,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    config = request.app.state.config
    backup_dir = resolve_configured_backup_dir(db, config)
    folder_backups = list_folder_backups(backup_dir)
    if backup_dir != config.backups_dir:
        # Also include pre-restore safety backups stored in config.backups_dir if distinct
        existing_names = {b["filename"] for b in folder_backups}
        for item in list_folder_backups(config.backups_dir):
            if item["filename"] not in existing_names:
                item["in_default_dir"] = True
                folder_backups.append(item)

    return request.app.state.templates.TemplateResponse(
        request,
        "settings/backup.html",
        {
            **_base_settings_ctx(db, current_user, section="backup", msg=msg, err=err),
            "backup_frequency": get_setting(db, "backup_frequency", "daily"),
            "backup_dir": str(backup_dir),
            "backup_retention_count": get_setting(db, "backup_retention_count", "14"),
            "folder_backups": folder_backups,
        },
    )


@router.get("/settings/backup/download")
def download_one_click_backup_route(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    tmp_dir, zip_path, res = create_backup_file_for_download(
        db, request.app.state.config, user=current_user
    )
    return FileResponse(
        path=str(zip_path),
        media_type="application/zip",
        filename=res.filename,
        background=BackgroundTask(shutil.rmtree, str(tmp_dir), True),
    )


@router.post("/settings/backup/dismiss-error")
def dismiss_backup_error_route(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    clear_backup_error(db)
    db.commit()
    return RedirectResponse(url="/settings/backup", status_code=303)


@router.post("/settings/backup/run-folder")
def run_folder_backup_now_route(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        create_backup_to_folder(
            db,
            request.app.state.config,
            user=current_user,
            trigger="manual_folder",
            apply_retention=True,
        )
    except Exception as exc:
        return _redirect_with_error("/settings/backup", exc)
    return RedirectResponse(url="/settings/backup?msg=folder_backup_done", status_code=303)


def _resolve_saved_backup_file(db: Session, config, filename: str) -> Path:
    """Safely resolve a backup archive filename inside the configured backup folder or default backups_dir."""
    if not _SAFE_BACKUP_FILENAME_RE.fullmatch(filename or ""):
        raise HTTPException(status_code=404, detail="Backup file not found.")

    backup_dir = resolve_configured_backup_dir(db, config)
    candidate = (backup_dir / filename).resolve()
    if candidate.parent == backup_dir.resolve() and candidate.is_file():
        return candidate
    alt = (config.backups_dir / filename).resolve()
    if alt.parent == config.backups_dir.resolve() and alt.is_file():
        return alt
    raise HTTPException(status_code=404, detail="Backup file not found.")


def _finalize_restore_response(
    request: Request,
    config,
    session_factory,
    actor_username: str,
):
    """Re-issue an admin session cookie after restore (or redirect to /login if account absent)."""
    with session_factory() as post_db:
        restored_admin = post_db.execute(
            select(User).where(
                User.username == actor_username,
                User.role == "admin",
                User.is_active.is_(True),
            )
        ).scalar_one_or_none()
        if restored_admin is None:
            response = RedirectResponse(url="/login", status_code=303)
            response.delete_cookie(config.session_cookie_name)
            return response

        new_token = create_user_session(
            post_db,
            restored_admin,
            max_age_seconds=config.session_max_age_seconds,
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        )

    response = RedirectResponse(url="/settings/backup?msg=restored", status_code=303)
    response.set_cookie(
        key=config.session_cookie_name,
        value=new_token,
        max_age=config.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return response


@router.get("/settings/backup/files/{filename}")
def download_saved_folder_backup_route(
    request: Request,
    filename: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    candidate = _resolve_saved_backup_file(db, request.app.state.config, filename)
    return FileResponse(
        path=str(candidate),
        media_type="application/zip",
        filename=filename,
    )


@router.post("/settings/backup/files/{filename}/restore")
def restore_saved_folder_backup_route(
    request: Request,
    filename: str,
    confirm_text: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if (confirm_text or "").strip() != "RESTORE":
        return RedirectResponse(
            url="/settings/backup?err=Please+type+RESTORE+exactly+to+confirm+restoring+from+backup.",
            status_code=303,
        )

    config = request.app.state.config
    candidate = _resolve_saved_backup_file(db, config, filename)
    actor_username = current_user.username
    engine = request.app.state.engine
    session_factory = request.app.state.session_factory
    run_migrations_fn = request.app.state.run_migrations

    # Close the request-scoped DB session before overwriting live SQLite pages
    db.close()

    try:
        restore_from_backup_archive(
            archive_path=candidate,
            archive_filename=filename,
            config=config,
            engine=engine,
            session_factory=session_factory,
            run_migrations_fn=run_migrations_fn,
            actor_username=actor_username,
        )
    except ValueError as exc:
        return _redirect_with_error("/settings/backup", exc)

    return _finalize_restore_response(request, config, session_factory, actor_username)


@router.post("/settings/backup/schedule")
def update_backup_schedule_route(
    request: Request,
    backup_frequency: str = Form("daily"),
    backup_dir: str = Form(""),
    backup_retention_count: int = Form(14),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        update_backup_schedule_settings(
            db,
            request.app.state.config,
            backup_frequency=backup_frequency,
            backup_dir=backup_dir,
            backup_retention_count=backup_retention_count,
            actor=current_user,
        )
    except ValueError as exc:
        return _redirect_with_error("/settings/backup", exc)
    return RedirectResponse(url="/settings/backup?msg=schedule_saved", status_code=303)


@router.post("/settings/backup/restore")
async def restore_backup_archive_route(
    request: Request,
    file: UploadFile = File(...),
    confirm_text: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if (confirm_text or "").strip() != "RESTORE":
        return RedirectResponse(
            url="/settings/backup?err=Please+type+RESTORE+exactly+to+confirm+restoring+from+backup.",
            status_code=303,
        )

    actor_username = current_user.username
    archive_name = file.filename or "uploaded_backup.zip"
    config = request.app.state.config
    engine = request.app.state.engine
    session_factory = request.app.state.session_factory
    run_migrations_fn = request.app.state.run_migrations

    # Stream uploaded archive directly to disk on data_dir's filesystem (no RAM buffering)
    staging_root = ensure_staging_parent(config)
    upload_tmp_dir = Path(tempfile.mkdtemp(prefix="collections_upload_", dir=staging_root))
    upload_zip_path = upload_tmp_dir / "upload.zip"

    try:
        total_written = 0
        with upload_zip_path.open("wb") as out_fh:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                out_fh.write(chunk)
                total_written += len(chunk)
                if total_written > MAX_RESTORE_UNCOMPRESSED_BYTES:
                    limit_gib = MAX_RESTORE_UNCOMPRESSED_BYTES / (1024**3)
                    raise ValueError(
                        f"Uploaded backup archive exceeds the configured {limit_gib:.0f} GiB safety limit."
                    )
        if total_written == 0:
            raise ValueError("Uploaded backup file is empty.")

        # Close the request-scoped DB session before overwriting live SQLite pages
        db.close()

        restore_from_backup_archive(
            archive_path=upload_zip_path,
            archive_filename=archive_name,
            config=config,
            engine=engine,
            session_factory=session_factory,
            run_migrations_fn=run_migrations_fn,
            actor_username=actor_username,
        )
    except ValueError as exc:
        return _redirect_with_error("/settings/backup", exc)
    finally:
        shutil.rmtree(upload_tmp_dir, ignore_errors=True)

    return _finalize_restore_response(request, config, session_factory, actor_username)
