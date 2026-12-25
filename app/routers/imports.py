"""Admin Import & Export wizard and history router (Settings -> Import & export)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ImportMapping, ObjectList, User
from app.modules import get_enabled_modules
from app.security import get_db, require_admin
from app.services.export_service import export_collection_csv, export_collection_xlsx
from app.services.media_service import read_upload_bounded
from app.services.import_service import (
    CORE_IMPORT_FIELDS,
    apply_saved_mapping_to_headers,
    build_error_report_csv,
    commit_import_session,
    create_import_session,
    list_import_jobs,
    list_saved_mappings,
    load_import_session_meta,
    parse_staged_spreadsheet,
    save_import_session_meta,
    save_named_mapping,
    suggest_column_mapping,
    undo_import_job,
    validate_and_dry_run,
)
from app.services.object_service import (
    create_custom_field_definition,
    list_custom_field_definitions,
)
from app.services.setup_service import get_setting, is_setup_completed

router = APIRouter()

MAX_SPREADSHEET_IMPORT_BYTES = 50 * 1024 * 1024  # 50 MB

_EXPIRED_URL = "/settings/import-export?err=Import+session+expired+or+not+found.+Please+upload+the+file+again."

IMPORT_MESSAGES = {
    "imported": "Spreadsheet import committed in a single transaction.",
    "undone": "Import undone — created objects removed and updated records restored.",
    "field_created": "Custom field created and ready to map.",
    "mapping_loaded": "Saved column mapping applied.",
}


def _settings_ctx(db: Session, current_user: User) -> dict[str, Any]:
    return {
        "current_user": current_user,
        "institution_name": get_setting(db, "institution_name", "Collections"),
        "enabled_modules": get_enabled_modules(db),
        "hide_tabs": True,
        "settings_section": "import_export",
        "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
    }


@router.get("/settings/import-export", response_class=HTMLResponse)
def import_export_hub_page(
    request: Request,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    jobs = list_import_jobs(db, limit=50)
    user_lists = list(db.execute(select(ObjectList).order_by(ObjectList.name.asc())).scalars().all())
    return request.app.state.templates.TemplateResponse(
        request,
        "imports/index.html",
        {
            **_settings_ctx(db, current_user),
            "import_jobs": jobs,
            "user_lists": user_lists,
            "flash_message": IMPORT_MESSAGES.get(msg, ""),
            "error_message": err or None,
        },
    )


@router.post("/settings/import/upload")
async def upload_import_file_route(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        raw_bytes = await read_upload_bounded(
            file, MAX_SPREADSHEET_IMPORT_BYTES, label="Spreadsheet"
        )
        sess = create_import_session(
            request.app.state.config,
            filename=file.filename or "upload.csv",
            raw_bytes=raw_bytes,
        )
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/settings/import-export?{qs}", status_code=303)

    return RedirectResponse(url=f"/settings/import/{sess['token']}/preview", status_code=303)


@router.get("/settings/import/{token}/preview", response_class=HTMLResponse)
def import_step1_preview_page(
    request: Request,
    token: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    config = request.app.state.config
    try:
        meta = load_import_session_meta(config, token)
    except LookupError:
        return RedirectResponse(url="/settings/import-export?err=Import+session+not+found", status_code=303)

    raw_path = config.data_dir / "imports_staging" / meta["raw_file"]
    parsed = parse_staged_spreadsheet(
        raw_path,
        encoding_override=meta.get("encoding"),
        delimiter_override=meta.get("delimiter"),
        header_row=int(meta.get("header_row") or 1),
    )

    return request.app.state.templates.TemplateResponse(
        request,
        "imports/preview.html",
        {
            **_settings_ctx(db, current_user),
            "meta": meta,
            "parsed": parsed,
        },
    )


@router.post("/settings/import/{token}/preview")
def update_import_preview_route(
    request: Request,
    token: str,
    encoding: str = Form("utf-8"),
    delimiter: str = Form(","),
    header_row: int = Form(1),
    next_action: str = Form("continue"),
    current_user: User = Depends(require_admin),
):
    config = request.app.state.config
    try:
        meta = load_import_session_meta(config, token)
    except LookupError:
        return RedirectResponse(url="/settings/import-export", status_code=303)

    if meta["ext"] != ".xlsx":
        meta["encoding"] = encoding
        meta["delimiter"] = "\t" if delimiter in ("\\t", "tab", "\t") else delimiter[:1] or ","
    if int(header_row) != int(meta.get("header_row") or 1):
        meta["mapping"] = {}
    meta["header_row"] = max(1, int(header_row))
    save_import_session_meta(config, token, meta)

    if next_action == "reparse":
        return RedirectResponse(url=f"/settings/import/{token}/preview", status_code=303)
    return RedirectResponse(url=f"/settings/import/{token}/map", status_code=303)


@router.get("/settings/import/{token}/map", response_class=HTMLResponse)
def import_step2_map_page(
    request: Request,
    token: str,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    config = request.app.state.config
    try:
        meta = load_import_session_meta(config, token)
    except LookupError:
        return RedirectResponse(url="/settings/import-export", status_code=303)

    raw_path = config.data_dir / "imports_staging" / meta["raw_file"]
    parsed = parse_staged_spreadsheet(
        raw_path,
        encoding_override=meta.get("encoding"),
        delimiter_override=meta.get("delimiter"),
        header_row=int(meta.get("header_row") or 1),
    )
    custom_defs = list_custom_field_definitions(db)

    if not meta.get("mapping"):
        meta["mapping"] = suggest_column_mapping(parsed["headers"], custom_defs)
        save_import_session_meta(config, token, meta)

    sample_col_values: dict[int, str] = {}
    for col_i in range(len(parsed["headers"])):
        samples = [r[col_i] for r in parsed["preview_rows"][:3] if col_i < len(r) and r[col_i]]
        sample_col_values[col_i] = " · ".join(samples[:2])

    return request.app.state.templates.TemplateResponse(
        request,
        "imports/map.html",
        {
            **_settings_ctx(db, current_user),
            "meta": meta,
            "parsed": parsed,
            "core_fields": CORE_IMPORT_FIELDS,
            "custom_defs": custom_defs,
            "saved_mappings": list_saved_mappings(db),
            "sample_col_values": sample_col_values,
            "flash_message": IMPORT_MESSAGES.get(msg, ""),
            "error_message": err or None,
        },
    )


@router.post("/settings/import/{token}/load-mapping")
def load_saved_mapping_route(
    request: Request,
    token: str,
    mapping_id: int = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    config = request.app.state.config
    try:
        meta = load_import_session_meta(config, token)
    except LookupError:
        return RedirectResponse(url=_EXPIRED_URL, status_code=303)
    record = db.get(ImportMapping, mapping_id)
    if record is not None:
        raw_path = config.data_dir / "imports_staging" / meta["raw_file"]
        parsed = parse_staged_spreadsheet(
            raw_path,
            encoding_override=meta.get("encoding"),
            delimiter_override=meta.get("delimiter"),
            header_row=int(meta.get("header_row") or 1),
        )
        meta["mapping"] = apply_saved_mapping_to_headers(record, parsed["headers"])
        save_import_session_meta(config, token, meta)
    return RedirectResponse(url=f"/settings/import/{token}/map?msg=mapping_loaded", status_code=303)


@router.post("/settings/import/{token}/custom-field")
def create_custom_field_in_wizard_route(
    request: Request,
    token: str,
    label: str = Form(...),
    field_type: str = Form("text"),
    choices_raw: str = Form(""),
    map_column_index: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    config = request.app.state.config
    try:
        meta = load_import_session_meta(config, token)
    except LookupError:
        return RedirectResponse(url=_EXPIRED_URL, status_code=303)
    try:
        defn = create_custom_field_definition(
            db,
            label=label,
            field_type=field_type,
            choices_raw=choices_raw,
            show_in_table=False,
            user=current_user,
        )
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/settings/import/{token}/map?{qs}", status_code=303)

    if map_column_index.strip().isdigit():
        mapping = dict(meta.get("mapping") or {})
        mapping[map_column_index.strip()] = f"cf:{defn.id}"
        meta["mapping"] = mapping
        save_import_session_meta(config, token, meta)

    return RedirectResponse(url=f"/settings/import/{token}/map?msg=field_created", status_code=303)


@router.post("/settings/import/{token}/map")
async def save_import_mapping_step_route(
    request: Request,
    token: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    config = request.app.state.config
    try:
        meta = load_import_session_meta(config, token)
    except LookupError:
        return RedirectResponse(url=_EXPIRED_URL, status_code=303)
    raw_path = config.data_dir / "imports_staging" / meta["raw_file"]
    parsed = parse_staged_spreadsheet(
        raw_path,
        encoding_override=meta.get("encoding"),
        delimiter_override=meta.get("delimiter"),
        header_row=int(meta.get("header_row") or 1),
    )

    form = await request.form()
    col_mapping: dict[str, str] = {}
    for idx in range(len(parsed["headers"])):
        col_mapping[str(idx)] = str(form.get(f"col_{idx}") or "ignore")

    meta["mapping"] = col_mapping
    meta["multi_value_delimiter"] = str(form.get("multi_value_delimiter") or ";")[:4]
    raw_df = str(form.get("date_format") or "mdy").strip().lower()
    meta["date_format"] = "dmy" if raw_df == "dmy" else "mdy"
    meta["image_folder"] = str(form.get("image_folder") or "").strip()
    meta["auto_create_locations"] = bool(form.get("auto_create_locations"))
    meta["auto_add_choices"] = bool(form.get("auto_add_choices"))
    save_import_session_meta(config, token, meta)

    save_name = str(form.get("save_mapping_name") or "").strip()
    if save_name:
        save_named_mapping(
            db,
            name=save_name,
            headers=parsed["headers"],
            col_mapping=col_mapping,
            user=current_user,
        )

    return RedirectResponse(url=f"/settings/import/{token}/validate", status_code=303)


@router.get("/settings/import/{token}/validate", response_class=HTMLResponse)
def import_step3_and_4_validate_dry_run_page(
    request: Request,
    token: str,
    mode: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    config = request.app.state.config
    try:
        meta = load_import_session_meta(config, token)
    except LookupError:
        return RedirectResponse(url="/settings/import-export", status_code=303)

    if mode in ("skip", "update", "create_new") and mode != meta.get("mode"):
        meta["mode"] = mode
        save_import_session_meta(config, token, meta)

    plan = validate_and_dry_run(db, config, meta=meta)

    return request.app.state.templates.TemplateResponse(
        request,
        "imports/validate.html",
        {
            **_settings_ctx(db, current_user),
            "meta": meta,
            "plan": plan,
            "error_message": err or None,
        },
    )


@router.get("/settings/import/{token}/errors.csv")
def download_import_error_report_route(
    request: Request,
    token: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    config = request.app.state.config
    try:
        meta = load_import_session_meta(config, token)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Import session not found.") from exc

    plan = validate_and_dry_run(db, config, meta=meta)
    csv_bytes = build_error_report_csv(plan.issues)
    stem = Path(meta["filename"]).stem
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{stem}_import_errors.csv"'},
    )


@router.post("/settings/import/{token}/commit")
def commit_import_route(
    request: Request,
    token: str,
    mode: str = Form("skip"),
    skip_error_rows: bool = Form(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    config = request.app.state.config
    try:
        meta = load_import_session_meta(config, token)
    except LookupError:
        return RedirectResponse(url="/settings/import-export?err=Import+session+not+found", status_code=303)

    if mode in ("skip", "update", "create_new"):
        meta["mode"] = mode
    meta["skip_error_rows"] = skip_error_rows
    save_import_session_meta(config, token, meta)

    try:
        commit_import_session(db, config, token=token, user=current_user)
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/settings/import/{token}/validate?{qs}", status_code=303)

    return RedirectResponse(url="/settings/import-export?msg=imported", status_code=303)


@router.post("/settings/import/jobs/{job_id}/undo")
def undo_import_job_route(
    request: Request,
    job_id: int,
    confirm_discard_edits: bool = Form(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        undo_import_job(
            db,
            request.app.state.config,
            job_id=job_id,
            user=current_user,
            confirm_discard_edits=confirm_discard_edits,
        )
    except (LookupError, ValueError) as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/settings/import-export?{qs}", status_code=303)
    return RedirectResponse(url="/settings/import-export?msg=undone", status_code=303)


@router.get("/settings/export")
def export_collection_route(
    format: str = "csv",
    export_scope: str = "full",
    view: str = "all",
    q: str = "",
    scope: str = "all",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    full = export_scope != "view"
    enabled_modules = get_enabled_modules(db)
    stamp = date.today().isoformat()

    if format.lower() == "xlsx":
        payload = export_collection_xlsx(
            db,
            full_collection=full,
            q=q,
            scope=scope,
            view=view,
            enabled_modules=enabled_modules,
        )
        return Response(
            content=payload,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="collections_export_{stamp}.xlsx"'},
        )

    payload = export_collection_csv(
        db,
        full_collection=full,
        q=q,
        scope=scope,
        view=view,
        enabled_modules=enabled_modules,
    )
    return Response(
        content=payload,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="collections_export_{stamp}.csv"'},
    )
