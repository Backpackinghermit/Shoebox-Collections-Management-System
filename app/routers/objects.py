"""Objects router: spreadsheet view, search/sort/filter, CRUD, media, locations, locking, and labels."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import CollectionObject, ConditionReport, CustodyReceipt, ObjectDocument, ObjectImage, ObjectList, TreatmentRecord, User
from app.security import get_db, get_optional_user, require_admin, require_editor, require_user
from app.services.audit_service import list_entity_audit_logs, log_audit_event
from app.services.bulk_edit_service import (
    BULK_EDITABLE_CORE_FIELDS,
    apply_bulk_edit,
    list_recent_bulk_batches,
    preview_bulk_edit,
    undo_bulk_edit,
)
from app.services.client_service import get_or_create_client_by_name, list_all_clients
from app.services.location_service import (
    create_location,
    list_active_locations,
    list_object_location_history,
    move_object_location,
)
from app.services.media_service import (
    MAX_IMAGE_BYTES,
    add_object_document_from_upload,
    add_object_image,
    delete_object_document,
    delete_object_image,
    ensure_image_preview,
    read_upload_bounded,
    reorder_object_image,
    set_primary_image,
    update_image_caption,
)
from app.services.object_service import (
    COMPLETED_STATUS,
    DEFAULT_CONDITION_OPTIONS,
    DEFAULT_STATUS_OPTIONS,
    OptimisticLockError,
    add_objects_to_general_list,
    create_custom_field_definition,
    create_object,
    delete_general_list,
    delete_object,
    format_custom_field_value,
    get_adjacent_object_ids,
    get_custom_field_choices,
    get_object_memberships,
    list_custom_field_definitions,
    query_objects,
    record_recent_object_event,
    remove_object_from_general_list,
    resolve_start_with_object_ids,
    update_general_list,
    update_object,
    update_object_status_inline,
)
from app.services.setup_service import get_setting, is_setup_completed, set_setting
from app.services.vocabulary_service import get_object_field_datalist_terms

router = APIRouter()

ALL_CORE_TABLE_COLUMNS: list[tuple[str, str]] = [
    ("accession_number", "Object / Job #"),
    ("title", "Title"),
    ("client", "Client"),
    ("accession_date", "Intake date"),
    ("object_type", "Object type"),
    ("maker", "Maker / Culture"),
    ("date", "Date"),
    ("medium", "Materials"),
    ("location", "Location"),
    ("condition", "Condition"),
    ("status", "Status"),
]
DEFAULT_CORE_TABLE_COLUMNS: list[str] = [
    "accession_number",
    "title",
    "client",
    "date",
    "medium",
    "location",
    "status",
]


def _get_user_visible_columns(
    db: Session, user: User, all_custom_defs: list[Any]
) -> tuple[set[str], list[Any]]:
    """Return (visible_core_column_keys, visible_custom_field_defs) for the current user."""
    raw = get_setting(db, f"user_columns:{user.id}", "").strip()
    if raw:
        try:
            saved = json.loads(raw)
            if isinstance(saved, list):
                core_keys = {"accession_number", "title"} | {
                    k for k in saved if isinstance(k, str) and not k.startswith("cf:")
                }
                cf_ids = {
                    int(k[3:])
                    for k in saved
                    if isinstance(k, str) and k.startswith("cf:") and k[3:].isdigit()
                }
                vis_cf = [d for d in all_custom_defs if d.id in cf_ids]
                return core_keys, vis_cf
        except (ValueError, TypeError):
            pass

    return set(DEFAULT_CORE_TABLE_COLUMNS), [d for d in all_custom_defs if d.show_in_table]

FLASH_MESSAGES: dict[str, str] = {
    "created": "Object created.",
    "saved": "Changes saved.",
    "deleted": "Object permanently deleted.",
    "moved": "Object location updated.",
    "image_added": "Image uploaded and thumbnail generated.",
    "images_added": "Images uploaded and thumbnails generated.",
    "image_updated": "Image updated.",
    "image_deleted": "Image removed.",
    "doc_added": "Document attached.",
    "doc_deleted": "Document removed.",
    "receipt_saved": "Custody receipt saved.",
    "receipt_deleted": "Custody receipt deleted.",
    "treatment_saved": "Treatment record saved.",
    "treatment_approved": "Treatment proposal marked approved — object moved to In treatment.",
    "treatment_deleted": "Treatment record deleted.",
    "report_deleted": "Condition report deleted.",
    "draft_saved": "Condition report draft saved.",
    "field_added": "Custom field added.",
    "list_added": "Added selection to list.",
    "view_created": "New list created.",
    "list_updated": "List updated.",
    "list_deleted": "List deleted.",
    "list_item_removed": "Removed object from list.",
}


def _safe_local_path(raw: str | None, fallback: str = "/") -> str:
    """Allow only safe relative same-origin redirect paths (reject protocol-relative '//host' and backslashes)."""
    s = (raw or "").strip()
    if not s or not s.startswith("/") or s.startswith("//") or "\\" in s or "\x00" in s:
        return fallback
    parsed = urlparse(s)
    if parsed.scheme or parsed.netloc:
        return fallback
    return s


def _parse_optional_int(raw: str | None) -> int | None:
    if raw is None or not str(raw).strip():
        return None
    try:
        return int(str(raw).strip())
    except ValueError:
        return None


def _base_context(db: Session, current_user: User, active_tab: str = "objects") -> dict[str, Any]:
    return {
        "current_user": current_user,
        "institution_name": get_setting(db, "institution_name", "Shoebox"),
        "active_tab": active_tab,
        "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
    }


def _extract_custom_inputs(form_data: Any, defs: list[Any]) -> dict[int, str]:
    custom_inputs: dict[int, str] = {}
    for defn in defs:
        key = f"cf_{defn.id}"
        if key in form_data:
            custom_inputs[defn.id] = str(form_data.get(key) or "")
    return custom_inputs


def _render_objects_table_page(
    *,
    request: Request,
    db: Session,
    current_user: User,
    bucket: str,
    q: str,
    scope: str,
    view: str,
    sort: str,
    dir: str,
    f_accession: str,
    f_title: str,
    f_maker: str,
    f_date_min: str,
    f_date_max: str,
    f_medium: str,
    f_location_id: str,
    f_client_id: str,
    f_status: str,
    page: int,
    per_page: int,
    msg: str,
) -> HTMLResponse:
    is_completed = bucket == "completed"
    base_path = "/completed" if is_completed else "/"
    active_tab = "completed" if is_completed else "objects"

    all_custom_defs = list_custom_field_definitions(db)
    visible_core_cols, table_custom_defs = _get_user_visible_columns(db, current_user, all_custom_defs)
    safe_per_page = 200 if int(per_page) >= 200 else 100

    f_cf: dict[int, str] = {}
    for defn in table_custom_defs:
        val = request.query_params.get(f"f_cf_{defn.id}", "").strip()
        if val:
            f_cf[defn.id] = val

    date_min_int = _parse_optional_int(f_date_min)
    date_max_int = _parse_optional_int(f_date_max)
    loc_id_int = _parse_optional_int(f_location_id)
    client_id_int = _parse_optional_int(f_client_id)
    sort_dir = "desc" if dir == "desc" else "asc"

    result = query_objects(
        db,
        q=q,
        scope=scope,
        view=view,
        bucket=bucket,
        sort=sort,
        direction=sort_dir,
        f_accession=f_accession,
        f_title=f_title,
        f_maker=f_maker,
        f_date_min=date_min_int,
        f_date_max=date_max_int,
        f_medium=f_medium,
        f_location_id=loc_id_int,
        f_client_id=client_id_int,
        f_status=f_status,
        f_cf=f_cf,
        table_custom_defs=table_custom_defs,
        page=page,
        per_page=safe_per_page,
    )

    locations = list_active_locations(db)
    clients = list_all_clients(db)
    active_filters = {
        "f_accession": f_accession.strip(),
        "f_title": f_title.strip(),
        "f_maker": f_maker.strip(),
        "f_date_min": str(date_min_int) if date_min_int is not None else "",
        "f_date_max": str(date_max_int) if date_max_int is not None else "",
        "f_medium": f_medium.strip(),
        "f_location_id": str(loc_id_int) if loc_id_int is not None else "",
        "f_client_id": str(client_id_int) if client_id_int is not None else "",
        "f_status": f_status.strip(),
    }
    has_column_filters = any(bool(v) for v in active_filters.values()) or bool(f_cf)

    def build_url(**overrides: Any) -> str:
        params: dict[str, Any] = {
            "q": q.strip(),
            "scope": scope if scope != "all" else "",
            "view": view if view != "all" else "",
            "sort": sort if sort != "accession_number" else "",
            "dir": sort_dir if (sort != "accession_number" or sort_dir != "asc") else "",
            "per_page": safe_per_page if safe_per_page != 100 else "",
            **active_filters,
        }
        for cid, cval in f_cf.items():
            params[f"f_cf_{cid}"] = cval
        params.update(overrides)
        cleaned = {k: v for k, v in params.items() if v not in (None, "", 1 if k == "page" else None)}
        qs = urlencode(cleaned)
        return f"{base_path}?{qs}" if qs else base_path

    active_custom_list: ObjectList | None = None
    if view.startswith("list:"):
        lid = _parse_optional_int(view.split(":", 1)[1])
        if lid:
            active_custom_list = db.get(ObjectList, lid)

    ctx = {
        **_base_context(db, current_user, active_tab=active_tab),
        "is_completed_view": is_completed,
        "list_base_path": base_path,
        "completed_status": COMPLETED_STATUS,
        "active_custom_list": active_custom_list,
        "search_query": q,
        "search_scope": scope,
        "current_view": view,
        "sort": sort,
        "dir": sort_dir,
        "filters": active_filters,
        "f_cf": f_cf,
        "has_column_filters": has_column_filters,
        "table_custom_defs": table_custom_defs,
        "all_custom_defs": all_custom_defs,
        "all_core_columns": ALL_CORE_TABLE_COLUMNS,
        "visible_core_cols": visible_core_cols,
        "visible_cf_ids": {d.id for d in table_custom_defs},
        "per_page": safe_per_page,
        "result": result,
        "locations": locations,
        "clients": clients,
        "status_options": DEFAULT_STATUS_OPTIONS,
        "flash_message": FLASH_MESSAGES.get(msg, ""),
        "build_url": build_url,
    }

    if request.headers.get("HX-Request") == "true" and request.headers.get("HX-Target") == "objects-table-region":
        return request.app.state.templates.TemplateResponse(
            request,
            "objects/_table_partial.html",
            ctx,
        )

    return request.app.state.templates.TemplateResponse(
        request,
        "objects/index.html",
        ctx,
    )


@router.get("/", response_class=HTMLResponse)
def all_objects_page(
    request: Request,
    q: str = "",
    scope: str = "all",
    view: str = "all",
    sort: str = "accession_number",
    dir: str = "asc",
    f_accession: str = "",
    f_title: str = "",
    f_maker: str = "",
    f_date_min: str = "",
    f_date_max: str = "",
    f_medium: str = "",
    f_location_id: str = "",
    f_client_id: str = "",
    f_status: str = "",
    page: int = 1,
    per_page: int = 100,
    msg: str = "",
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    if current_user is None:
        return RedirectResponse(url="/login", status_code=303)

    return _render_objects_table_page(
        request=request,
        db=db,
        current_user=current_user,
        bucket="active",
        q=q,
        scope=scope,
        view=view,
        sort=sort,
        dir=dir,
        f_accession=f_accession,
        f_title=f_title,
        f_maker=f_maker,
        f_date_min=f_date_min,
        f_date_max=f_date_max,
        f_medium=f_medium,
        f_location_id=f_location_id,
        f_client_id=f_client_id,
        f_status=f_status,
        page=page,
        per_page=per_page,
        msg=msg,
    )


@router.get("/completed", response_class=HTMLResponse)
def completed_objects_page(
    request: Request,
    q: str = "",
    scope: str = "all",
    view: str = "all",
    sort: str = "accession_number",
    dir: str = "asc",
    f_accession: str = "",
    f_title: str = "",
    f_maker: str = "",
    f_date_min: str = "",
    f_date_max: str = "",
    f_medium: str = "",
    f_location_id: str = "",
    f_client_id: str = "",
    f_status: str = "",
    page: int = 1,
    per_page: int = 100,
    msg: str = "",
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    if current_user is None:
        return RedirectResponse(url="/login", status_code=303)

    return _render_objects_table_page(
        request=request,
        db=db,
        current_user=current_user,
        bucket="completed",
        q=q,
        scope=scope,
        view=view,
        sort=sort,
        dir=dir,
        f_accession=f_accession,
        f_title=f_title,
        f_maker=f_maker,
        f_date_min=f_date_min,
        f_date_max=f_date_max,
        f_medium=f_medium,
        f_location_id=f_location_id,
        f_client_id=f_client_id,
        f_status=f_status,
        page=page,
        per_page=per_page,
        msg=msg,
    )


@router.post("/objects/columns")
async def save_user_table_columns_route(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    form = await request.form()
    if form.get("reset") == "true":
        set_setting(db, f"user_columns:{current_user.id}", "", user_id=current_user.id)
    else:
        selected = ["accession_number", "title"]
        for val in form.getlist("columns"):
            s = str(val).strip()
            if s and s not in selected:
                selected.append(s)
        set_setting(db, f"user_columns:{current_user.id}", json.dumps(selected), user_id=current_user.id)
    db.commit()
    return RedirectResponse(url="/", status_code=303)


def _build_bulk_field_meta(custom_defs) -> dict[str, dict[str, Any]]:
    meta: dict[str, dict[str, Any]] = {
        "status": {"type": "select", "options": DEFAULT_STATUS_OPTIONS},
        "condition": {"type": "select", "options": DEFAULT_CONDITION_OPTIONS},
    }
    for d in custom_defs:
        key = f"cf:{d.id}"
        if d.field_type == "choice":
            meta[key] = {"type": "select", "options": get_custom_field_choices(d)}
        elif d.field_type in ("date", "number"):
            meta[key] = {"type": d.field_type}
    return meta


@router.get("/objects/bulk-edit", response_class=HTMLResponse)
def bulk_edit_page(
    request: Request,
    ids: str = "",
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    selected_ids = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    custom_defs = list_custom_field_definitions(db)
    return request.app.state.templates.TemplateResponse(
        request,
        "objects/bulk_edit.html",
        {
            **_base_context(db, current_user, active_tab="objects"),
            "selected_ids": selected_ids,
            "core_fields": BULK_EDITABLE_CORE_FIELDS,
            "custom_defs": custom_defs,
            "field_meta": _build_bulk_field_meta(custom_defs),
            "locations": list_active_locations(db),
            "form_state": {
                "action": "set_field",
                "field": "status",
                "new_value": "",
                "find_text": "",
                "replace_text": "",
                "location_id": "",
                "move_reason": "",
            },
            "preview": None,
            "version_map_json": "{}",
            "apply_result": None,
            "recent_batches": list_recent_bulk_batches(db),
            "flash_message": msg,
            "error_message": err or None,
        },
    )


@router.post("/objects/bulk-edit/preview", response_class=HTMLResponse)
def bulk_edit_preview_route(
    request: Request,
    selected_ids: str = Form(""),
    action: str = Form("set_field"),
    field: str = Form("status"),
    new_value: str = Form(""),
    find_text: str = Form(""),
    replace_text: str = Form(""),
    location_id: str = Form(""),
    move_reason: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj_ids = [int(x) for x in selected_ids.split(",") if x.strip().isdigit()]
    loc_id_int = int(location_id) if location_id.strip().isdigit() else None
    form_state = {
        "action": action,
        "field": field,
        "new_value": new_value,
        "find_text": find_text,
        "replace_text": replace_text,
        "location_id": location_id,
        "move_reason": move_reason,
    }
    error_message: str | None = None
    preview_data: dict[str, Any] | None = None
    version_map_json = "{}"
    try:
        preview_data = preview_bulk_edit(
            db,
            object_ids=obj_ids,
            action=action,
            field=field,
            new_value=new_value,
            find_text=find_text,
            replace_text=replace_text,
            location_id=loc_id_int,
            move_reason=move_reason,
            user=current_user,
        )
        version_map_json = json.dumps(preview_data["version_map"])
    except ValueError as exc:
        error_message = str(exc)

    custom_defs = list_custom_field_definitions(db)
    return request.app.state.templates.TemplateResponse(
        request,
        "objects/bulk_edit.html",
        {
            **_base_context(db, current_user, active_tab="objects"),
            "selected_ids": obj_ids,
            "core_fields": BULK_EDITABLE_CORE_FIELDS,
            "custom_defs": custom_defs,
            "field_meta": _build_bulk_field_meta(custom_defs),
            "locations": list_active_locations(db),
            "form_state": form_state,
            "preview": preview_data,
            "version_map_json": version_map_json,
            "apply_result": None,
            "recent_batches": list_recent_bulk_batches(db),
            "flash_message": "",
            "error_message": error_message,
        },
        status_code=400 if error_message else 200,
    )


@router.post("/objects/bulk-edit/apply", response_class=HTMLResponse)
def bulk_edit_apply_route(
    request: Request,
    selected_ids: str = Form(""),
    version_map_json: str = Form("{}"),
    action: str = Form("set_field"),
    field: str = Form("status"),
    new_value: str = Form(""),
    find_text: str = Form(""),
    replace_text: str = Form(""),
    location_id: str = Form(""),
    move_reason: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj_ids = [int(x) for x in selected_ids.split(",") if x.strip().isdigit()]
    loc_id_int = int(location_id) if location_id.strip().isdigit() else None
    try:
        raw_vm = json.loads(version_map_json or "{}")
        version_map = {int(k): int(v) for k, v in raw_vm.items()}
    except (ValueError, TypeError):
        version_map = {}

    error_message: str | None = None
    apply_result: dict[str, Any] | None = None
    try:
        apply_result = apply_bulk_edit(
            db,
            object_ids=obj_ids,
            version_map=version_map,
            action=action,
            field=field,
            new_value=new_value,
            find_text=find_text,
            replace_text=replace_text,
            location_id=loc_id_int,
            move_reason=move_reason,
            user=current_user,
        )
    except ValueError as exc:
        error_message = str(exc)

    custom_defs = list_custom_field_definitions(db)
    return request.app.state.templates.TemplateResponse(
        request,
        "objects/bulk_edit.html",
        {
            **_base_context(db, current_user, active_tab="objects"),
            "selected_ids": [],
            "core_fields": BULK_EDITABLE_CORE_FIELDS,
            "custom_defs": custom_defs,
            "field_meta": _build_bulk_field_meta(custom_defs),
            "locations": list_active_locations(db),
            "form_state": {
                "action": "set_field",
                "field": "status",
                "new_value": "",
                "find_text": "",
                "replace_text": "",
                "location_id": "",
                "move_reason": "",
            },
            "preview": None,
            "version_map_json": "{}",
            "apply_result": apply_result,
            "recent_batches": list_recent_bulk_batches(db),
            "flash_message": "",
            "error_message": error_message,
        },
        status_code=400 if error_message else 200,
    )


@router.post("/objects/bulk-edit/undo/{batch_id}")
def bulk_edit_undo_route(
    batch_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    try:
        res = undo_bulk_edit(db, batch_id=batch_id, user=current_user)
        msg = f"Undid bulk edit: restored {res['restored_count']} object(s)"
        if res["skipped_conflicts"]:
            msg += f" ({len(res['skipped_conflicts'])} skipped because modified since)."
        return RedirectResponse(url=f"/objects/bulk-edit?{urlencode({'msg': msg})}", status_code=303)
    except (LookupError, ValueError) as exc:
        return RedirectResponse(url=f"/objects/bulk-edit?{urlencode({'err': str(exc)})}", status_code=303)


@router.post("/objects/views/new")
def create_new_view(
    name: str = Form(...),
    description: str = Form(""),
    start_with: str = Form("empty"),
    selected_ids: str = Form(""),
    search_q: str = Form(""),
    search_scope: str = Form("all"),
    f_status: str = Form(""),
    f_medium: str = Form(""),
    f_maker: str = Form(""),
    f_location_id: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    clean_name = name.strip()
    if not clean_name:
        return RedirectResponse(url="/", status_code=303)

    is_saved_view = start_with == "saved_view"
    filter_json: str | None = None
    if is_saved_view:
        criteria = {
            k: v
            for k, v in {
                "q": search_q.strip(),
                "scope": search_scope,
                "f_status": f_status.strip(),
                "f_medium": f_medium.strip(),
                "f_maker": f_maker.strip(),
                "f_location_id": f_location_id.strip(),
            }.items()
            if v
        }
        filter_json = json.dumps(criteria)

    lst = ObjectList(
        name=clean_name[:160],
        list_type="saved_view" if is_saved_view else "general",
        filter_json=filter_json,
        description=description.strip() or None,
        created_by=current_user.id,
    )
    db.add(lst)
    db.flush()
    log_audit_event(
        db,
        user=current_user,
        entity_type="list",
        entity_id=lst.id,
        action="create",
        summary=f"Created {'saved view' if is_saved_view else 'list'} '{lst.name}'",
    )
    db.commit()

    if not is_saved_view and start_with in ("selected", "search"):
        init_ids = resolve_start_with_object_ids(
            db,
            start_with=start_with,
            selected_ids_raw=selected_ids,
            search_q=search_q,
            search_scope=search_scope,
        )
        if init_ids:
            add_objects_to_general_list(db, object_ids=init_ids, list_id=lst.id, user=current_user)

    return RedirectResponse(url=f"/?view=list:{lst.id}&msg=view_created", status_code=303)


@router.post("/objects/lists/{list_id}/edit")
def edit_general_list_route(
    list_id: int,
    name: str = Form(...),
    description: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    try:
        update_general_list(db, list_id=list_id, name=name, description=description, user=current_user)
    except (LookupError, ValueError):
        return RedirectResponse(url="/", status_code=303)
    return RedirectResponse(url=f"/?view=list:{list_id}&msg=list_updated", status_code=303)


@router.post("/objects/lists/{list_id}/delete")
def delete_general_list_route(
    list_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    try:
        delete_general_list(db, list_id=list_id, user=current_user)
    except LookupError:
        pass
    return RedirectResponse(url="/?msg=list_deleted", status_code=303)


@router.post("/objects/lists/{list_id}/remove/{object_id}")
def remove_object_from_list_route(
    list_id: int,
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    remove_object_from_general_list(db, list_id=list_id, object_id=object_id, user=current_user)
    return RedirectResponse(url=f"/?view=list:{list_id}&msg=list_item_removed", status_code=303)


@router.post("/objects/lists/add")
async def add_objects_to_list_route(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    form = await request.form()
    raw_ids = form.getlist("object_ids")
    obj_ids: list[int] = []
    for item in raw_ids:
        for part in str(item).split(","):
            parsed = _parse_optional_int(part)
            if parsed:
                obj_ids.append(parsed)

    target_ref = str(form.get("target_ref") or "").strip()
    list_id = _parse_optional_int(str(form.get("list_id") or ""))
    new_list_name = str(form.get("new_list_name") or "").strip()
    return_to = _safe_local_path(str(form.get("return_to") or "/"), "/")

    if not new_list_name and target_ref.startswith("list:"):
        tid = _parse_optional_int(target_ref.split(":", 1)[1])
        if tid is not None:
            list_id = tid

    try:
        target_list, _ = add_objects_to_general_list(
            db,
            object_ids=obj_ids,
            list_id=list_id,
            new_list_name=new_list_name or None,
            user=current_user,
        )
    except ValueError:
        return RedirectResponse(url=return_to, status_code=303)

    sep = "&" if "?" in return_to else "?"
    if return_to == "/":
        return RedirectResponse(url=f"/?view=list:{target_list.id}&msg=list_added", status_code=303)
    return RedirectResponse(url=f"{return_to}{sep}msg=list_added", status_code=303)


@router.get("/objects/new", response_class=HTMLResponse)
def new_object_page(
    request: Request,
    client_id: int | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    custom_defs = list_custom_field_definitions(db)
    base_ctx = _base_context(db, current_user)
    vocab_datalists = get_object_field_datalist_terms(db)
    return request.app.state.templates.TemplateResponse(
        request,
        "objects/new.html",
        {
            **base_ctx,
            "vocab_datalists": vocab_datalists,
            "locations": list_active_locations(db),
            "clients": list_all_clients(db),
            "status_options": DEFAULT_STATUS_OPTIONS,
            "condition_options": DEFAULT_CONDITION_OPTIONS,
            "custom_defs": custom_defs,
            "custom_choices": {d.id: get_custom_field_choices(d) for d in custom_defs},
            "form_data": {
                "status": "Intake / Pending",
                "client_id": str(client_id) if client_id else "",
            },
            "custom_values": {},
            "form_error": None,
        },
    )


@router.post("/objects/new", response_class=HTMLResponse)
async def create_object_route(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    form = await request.form()
    custom_defs = list_custom_field_definitions(db)
    custom_inputs = _extract_custom_inputs(form, custom_defs)
    new_client_name = str(form.get("new_client_name") or "").strip()
    client_id_val = str(form.get("client_id") or "").strip()
    payload = {
        "accession_number": form.get("accession_number", ""),
        "accession_date": form.get("accession_date", ""),
        "client_id": client_id_val,
        "client_reference": form.get("client_reference", ""),
        "title": form.get("title", ""),
        "object_type": form.get("object_type", ""),
        "description": form.get("description", ""),
        "maker": form.get("maker", ""),
        "date_display": form.get("date_display", ""),
        "date_start": form.get("date_start", ""),
        "date_end": form.get("date_end", ""),
        "medium": form.get("medium", ""),
        "dimensions": form.get("dimensions", ""),
        "condition": form.get("condition", ""),
        "condition_notes": form.get("condition_notes", ""),
        "provenance": form.get("provenance", ""),
        "credit_line": form.get("credit_line", ""),
        "keywords": form.get("keywords", ""),
        "notes": form.get("notes", ""),
        "status": form.get("status", "Intake / Pending"),
        "current_location_id": form.get("current_location_id", ""),
    }

    try:
        if new_client_name:
            created_client = get_or_create_client_by_name(
                db, name=new_client_name, user=current_user, auto_commit=False
            )
            payload["client_id"] = str(created_client.id)
        obj = create_object(
            db,
            data=payload,
            custom_inputs=custom_inputs,
            user=current_user,
        )
    except ValueError as exc:
        db.rollback()
        base_ctx = _base_context(db, current_user)
        vocab_datalists = get_object_field_datalist_terms(db)
        return request.app.state.templates.TemplateResponse(
            request,
            "objects/new.html",
            {
                **base_ctx,
                "vocab_datalists": vocab_datalists,
                "locations": list_active_locations(db),
                "clients": list_all_clients(db),
                "status_options": DEFAULT_STATUS_OPTIONS,
                "condition_options": DEFAULT_CONDITION_OPTIONS,
                "custom_defs": custom_defs,
                "custom_choices": {d.id: get_custom_field_choices(d) for d in custom_defs},
                "form_data": {**payload, "new_client_name": new_client_name},
                "custom_values": custom_inputs,
                "form_error": str(exc),
            },
            status_code=400,
        )

    raw_uploads = [
        item
        for item in form.getlist("primary_image")
        if hasattr(item, "read") and getattr(item, "filename", "")
    ]
    caption_val = str(form.get("image_caption") or "") if len(raw_uploads) == 1 else ""
    uploaded_count = 0
    image_errors: list[str] = []
    for upload in raw_uploads:
        try:
            img_bytes = await read_upload_bounded(upload, MAX_IMAGE_BYTES, label="Image")
            if not img_bytes:
                continue
            add_object_image(
                db,
                request.app.state.config,
                obj=obj,
                filename=upload.filename,
                content_type=getattr(upload, "content_type", None),
                data_bytes=img_bytes,
                caption=caption_val,
                make_primary=(uploaded_count == 0),
                user=current_user,
            )
            uploaded_count += 1
        except ValueError as exc:
            image_errors.append(f"{upload.filename}: {exc}")

    params: dict[str, str] = {"msg": "created"}
    if image_errors:
        params["err"] = "; ".join(image_errors)
    return RedirectResponse(url=f"/objects/{obj.id}?{urlencode(params)}", status_code=303)


def _render_object_detail(
    request: Request,
    db: Session,
    *,
    obj: CollectionObject,
    current_user: User,
    subtab: str = "overview",
    edit_mode: bool = False,
    selected_img_id: int | None = None,
    flash_message: str = "",
    form_error: str | None = None,
    conflict_error: str | None = None,
    draft_data: dict[str, Any] | None = None,
    draft_custom: dict[int, str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    allowed_tabs = {"overview", "custody", "condition", "treatment", "locations", "documents", "history"}
    if subtab not in allowed_tabs:
        subtab = "overview"

    images = sorted(obj.images, key=lambda im: (im.sort_order, im.id))
    active_image: ObjectImage | None = None
    if selected_img_id:
        active_image = next((im for im in images if im.id == selected_img_id), None)
    if active_image is None and images:
        active_image = next((im for im in images if im.is_primary), images[0])

    documents = sorted(obj.documents, key=lambda d: (d.uploaded_at, d.id), reverse=True)
    custom_defs = list_custom_field_definitions(db)
    cv_by_fid = {cv.field_id: cv for cv in obj.custom_values}
    stored_custom_map = {d.id: format_custom_field_value(d, cv_by_fid.get(d.id)) for d in custom_defs}

    prev_id, next_id = get_adjacent_object_ids(db, obj)
    memberships = get_object_memberships(db, obj.id)
    all_lists = list(db.execute(select(ObjectList).order_by(ObjectList.name.asc())).scalars().all())

    keywords_list = [k.strip() for k in (obj.keywords or "").split(",") if k.strip()]
    materials_list = [m.strip() for m in (obj.medium or "").split(",") if m.strip()]

    creator_user = db.get(User, obj.created_by) if obj.created_by else None
    updater_user = db.get(User, obj.updated_by) if obj.updated_by else None

    parts_sorted = sorted(obj.parts, key=lambda p: (p.accession_number, p.id))
    next_suffix = chr(ord("a") + len(parts_sorted)) if len(parts_sorted) < 26 else str(len(parts_sorted) + 1)
    suggested_part_number = f"{obj.accession_number}{next_suffix}"
    cond_reports = sorted(obj.condition_reports, key=lambda r: (r.checked_date, r.id), reverse=True)
    custody_receipts = sorted(obj.custody_receipts, key=lambda r: (r.receipt_date, r.id), reverse=True)
    treatment_records = sorted(obj.treatment_records, key=lambda t: (t.record_date, t.id), reverse=True)

    return request.app.state.templates.TemplateResponse(
        request,
        "objects/detail.html",
        {
            **_base_context(db, current_user),
            "completed_status": COMPLETED_STATUS,
            "vocab_datalists": get_object_field_datalist_terms(db),
            "obj": obj,
            "parts": parts_sorted,
            "suggested_part_number": suggested_part_number,
            "condition_reports": cond_reports,
            "custody_receipts": custody_receipts,
            "treatment_records": treatment_records,
            "subtab": subtab,
            "edit_mode": edit_mode,
            "images": images,
            "active_image": active_image,
            "documents": documents,
            "custom_defs": custom_defs,
            "custom_choices": {d.id: get_custom_field_choices(d) for d in custom_defs},
            "stored_custom_map": stored_custom_map,
            "form_data": draft_data,
            "draft_custom": draft_custom,
            "locations": list_active_locations(db),
            "clients": list_all_clients(db),
            "location_history": list_object_location_history(db, obj.id),
            "audit_logs": list_entity_audit_logs(
                db, entity_type="object", entity_id=obj.id, since=obj.created_at
            ),
            "memberships": memberships,
            "all_lists": [lst for lst in all_lists if lst.list_type != "saved_view"],
            "prev_id": prev_id,
            "next_id": next_id,
            "keywords_list": keywords_list,
            "materials_list": materials_list,
            "status_options": DEFAULT_STATUS_OPTIONS,
            "condition_options": DEFAULT_CONDITION_OPTIONS,
            "creator_name": creator_user.display_name if creator_user else "System",
            "updater_name": updater_user.display_name if updater_user else "System",
            "flash_message": flash_message,
            "form_error": form_error,
            "conflict_error": conflict_error,
        },
        status_code=status_code,
    )


def _load_object_or_404(db: Session, object_id: int) -> CollectionObject:
    stmt = (
        select(CollectionObject)
        .options(
            selectinload(CollectionObject.current_location),
            selectinload(CollectionObject.client),
            selectinload(CollectionObject.parent_object),
            selectinload(CollectionObject.parts),
            selectinload(CollectionObject.condition_reports).selectinload(ConditionReport.documents),
            selectinload(CollectionObject.custody_receipts).selectinload(CustodyReceipt.documents),
            selectinload(CollectionObject.custody_receipts).selectinload(CustodyReceipt.condition_report),
            selectinload(CollectionObject.treatment_records).selectinload(TreatmentRecord.documents),
            selectinload(CollectionObject.treatment_records).selectinload(TreatmentRecord.condition_report),
            selectinload(CollectionObject.treatment_records).selectinload(TreatmentRecord.source_proposal),
            selectinload(CollectionObject.images),
            selectinload(CollectionObject.documents).selectinload(ObjectDocument.condition_report),
            selectinload(CollectionObject.documents).selectinload(ObjectDocument.custody_receipt),
            selectinload(CollectionObject.documents).selectinload(ObjectDocument.treatment_record),
            selectinload(CollectionObject.custom_values),
        )
        .where(CollectionObject.id == object_id)
    )
    obj = db.execute(stmt).scalar_one_or_none()
    if obj is None:
        raise HTTPException(status_code=404, detail="Object not found.")
    return obj


@router.get("/objects/{object_id}", response_class=HTMLResponse)
def object_detail_page(
    request: Request,
    object_id: int,
    tab: str = "overview",
    edit: int = 0,
    img: int | None = None,
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    obj = _load_object_or_404(db, object_id)
    record_recent_object_event(db, user=current_user, object_id=obj.id, action="viewed")
    db.commit()

    return _render_object_detail(
        request,
        db,
        obj=obj,
        current_user=current_user,
        subtab=tab,
        edit_mode=bool(edit),
        selected_img_id=img,
        flash_message=FLASH_MESSAGES.get(msg, ""),
        form_error=err or None,
    )


@router.post("/objects/{object_id}/edit", response_class=HTMLResponse)
async def update_object_route(
    request: Request,
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    form = await request.form()
    edit_tab = str(form.get("edit_tab") or "").strip()
    existing = _load_object_or_404(db, object_id)
    custom_defs = list_custom_field_definitions(db)

    try:
        expected_version = int(str(form.get("version") or "0"))
    except ValueError:
        expected_version = 0

    # Start from the existing record so tab-scoped edits only modify the fields on that tab
    payload: dict[str, Any] = {
        "accession_number": existing.accession_number,
        "accession_date": existing.accession_date.isoformat() if existing.accession_date else "",
        "client_id": str(existing.client_id) if existing.client_id is not None else "",
        "client_reference": existing.client_reference or "",
        "title": existing.title,
        "object_type": existing.object_type or "",
        "description": existing.description or "",
        "maker": existing.maker or "",
        "date_display": existing.date_display or "",
        "date_start": str(existing.date_start) if existing.date_start is not None else "",
        "date_end": str(existing.date_end) if existing.date_end is not None else "",
        "medium": existing.medium or "",
        "dimensions": existing.dimensions or "",
        "condition": existing.condition or "",
        "condition_notes": existing.condition_notes or "",
        "provenance": existing.provenance or "",
        "credit_line": existing.credit_line or "",
        "keywords": existing.keywords or "",
        "notes": existing.notes or "",
        "status": existing.status,
        "current_location_id": str(existing.current_location_id) if existing.current_location_id is not None else "",
    }
    for key in list(payload.keys()):
        if key in form:
            payload[key] = form.get(key, "")

    new_client_name = str(form.get("new_client_name") or "").strip()
    if new_client_name:
        try:
            created_client = get_or_create_client_by_name(
                db, name=new_client_name, user=current_user, auto_commit=False
            )
            payload["client_id"] = str(created_client.id)
        except ValueError as exc:
            db.rollback()
            fresh_obj = _load_object_or_404(db, object_id)
            return _render_object_detail(
                request,
                db,
                obj=fresh_obj,
                current_user=current_user,
                subtab=edit_tab or "overview",
                edit_mode=True,
                form_error=str(exc),
                draft_data=payload,
                draft_custom=_extract_custom_inputs(form, custom_defs),
                status_code=400,
            )

    # Recompute sort years when date_display is edited without explicit date_start/date_end inputs
    if "date_display" in form and "date_start" not in form and "date_end" not in form:
        if str(form.get("date_display") or "").strip() != (existing.date_display or "").strip():
            payload["date_start"] = ""
            payload["date_end"] = ""

    if edit_tab == "condition":
        cv_by_fid = {cv.field_id: cv for cv in existing.custom_values}
        custom_inputs = {d.id: format_custom_field_value(d, cv_by_fid.get(d.id)) for d in custom_defs}
    else:
        custom_inputs = _extract_custom_inputs(form, custom_defs)

    try:
        update_object(
            db,
            object_id=object_id,
            expected_version=expected_version,
            data=payload,
            custom_inputs=custom_inputs,
            user=current_user,
        )
        tab_qs = f"tab={edit_tab}&" if edit_tab in ("overview", "condition") else ""
        return RedirectResponse(url=f"/objects/{object_id}?{tab_qs}msg=saved", status_code=303)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Object not found.") from exc
    except OptimisticLockError as exc:
        fresh_obj = _load_object_or_404(db, object_id)
        return _render_object_detail(
            request,
            db,
            obj=fresh_obj,
            current_user=current_user,
            subtab=edit_tab or "overview",
            edit_mode=True,
            conflict_error=exc.message,
            draft_data=payload,
            draft_custom=custom_inputs,
            status_code=409,
        )
    except ValueError as exc:
        fresh_obj = _load_object_or_404(db, object_id)
        return _render_object_detail(
            request,
            db,
            obj=fresh_obj,
            current_user=current_user,
            subtab=edit_tab or "overview",
            edit_mode=True,
            form_error=str(exc),
            draft_data=payload,
            draft_custom=custom_inputs,
            status_code=400,
        )


@router.post("/objects/{object_id}/needs-conservation")
def toggle_needs_conservation_route(
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_or_404(db, object_id)
    obj.needs_conservation = not bool(obj.needs_conservation)
    obj.version += 1
    obj.updated_by = current_user.id
    log_audit_event(
        db,
        user=current_user,
        entity_type="object",
        entity_id=obj.id,
        action="update",
        summary=f"{'Flagged' if obj.needs_conservation else 'Cleared'} 'Needs conservation' on {obj.accession_number}",
        changes={"needs_conservation": {"old": not obj.needs_conservation, "new": obj.needs_conservation}},
    )
    db.commit()
    return RedirectResponse(url=f"/objects/{object_id}?tab=condition&msg=saved", status_code=303)


@router.post("/objects/{object_id}/status")
def update_object_status_route(
    request: Request,
    object_id: int,
    status: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    try:
        update_object_status_inline(db, object_id=object_id, new_status=status, user=current_user)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Object not found.") from exc
    except ValueError as exc:
        if request.headers.get("HX-Request") == "true":
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)
    if request.headers.get("HX-Request") == "true":
        return HTMLResponse(content="Saved", status_code=200)
    return RedirectResponse(url=f"/objects/{object_id}?msg=saved", status_code=303)


@router.post("/objects/{object_id}/delete")
def delete_object_route(
    request: Request,
    object_id: int,
    confirm_accession: str = Form(""),
    return_to: str = Form("/"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    obj = db.get(CollectionObject, object_id)
    if obj is None:
        raise HTTPException(status_code=404, detail="Object not found.")
    safe_ret = _safe_local_path(return_to, f"/objects/{object_id}")
    if (confirm_accession or "").strip() != obj.accession_number:
        qs = urlencode({"err": f"Type '{obj.accession_number}' exactly to confirm permanent deletion."})
        return RedirectResponse(url=f"{safe_ret}?{qs}", status_code=303)
    try:
        delete_object(db, request.app.state.config, object_id=object_id, user=current_user)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Object not found.") from exc
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"{safe_ret}?{qs}", status_code=303)
    dest = safe_ret if safe_ret.startswith("/settings/") else "/"
    return RedirectResponse(url=f"{dest}?msg=deleted", status_code=303)


@router.post("/objects/{object_id}/parts/new")
def create_object_part_route(
    object_id: int,
    accession_number: str = Form(...),
    title: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    parent = _load_object_or_404(db, object_id)
    try:
        part = create_object(
            db,
            data={
                "accession_number": accession_number,
                "title": title,
                "status": parent.status,
                "current_location_id": str(parent.current_location_id) if parent.current_location_id else "",
            },
            custom_inputs={},
            user=current_user,
        )
        part.parent_object_id = parent.id
        part.client_id = parent.client_id
        db.commit()
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)
    return RedirectResponse(url=f"/objects/{object_id}?msg=saved", status_code=303)


@router.post("/objects/{object_id}/move")
def move_object_route(
    object_id: int,
    to_location_id: str = Form(""),
    new_location_name: str = Form(""),
    new_location_parent_id: str = Form(""),
    reason: str = Form(""),
    move_parts: str | None = Form(None),
    return_tab: str = Form("overview"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_or_404(db, object_id)
    target_loc_id = _parse_optional_int(to_location_id)

    try:
        if new_location_name.strip():
            if current_user.role != "admin":
                raise ValueError("Only administrators can add new locations to the managed list.")
            created_loc = create_location(
                db,
                name=new_location_name,
                parent_id=_parse_optional_int(new_location_parent_id),
                user=current_user,
            )
            target_loc_id = created_loc.id

        move_object_location(
            db,
            obj=obj,
            to_location_id=target_loc_id,
            reason=reason,
            user=current_user,
        )
        if move_parts == "true" and obj.parts:
            for part in obj.parts:
                move_object_location(
                    db,
                    obj=part,
                    to_location_id=target_loc_id,
                    reason=reason or f"Moved with parent {obj.accession_number}",
                    user=current_user,
                )
    except ValueError as exc:
        qs = urlencode({"tab": return_tab, "err": str(exc)})
        return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)

    qs = urlencode({"tab": return_tab, "msg": "moved"})
    return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)


@router.post("/objects/{object_id}/custom-fields")
def add_custom_field_inline_route(
    object_id: int,
    label: str = Form(...),
    field_type: str = Form("text"),
    choices_raw: str = Form(""),
    show_in_table: bool = Form(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    _load_object_or_404(db, object_id)
    try:
        create_custom_field_definition(
            db,
            label=label,
            field_type=field_type,
            choices_raw=choices_raw,
            show_in_table=show_in_table,
            user=current_user,
        )
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)
    return RedirectResponse(url=f"/objects/{object_id}?msg=field_added", status_code=303)


@router.get("/objects/{object_id}/images/{image_id}/preview")
def get_object_image_preview_route(
    request: Request,
    object_id: int,
    image_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    image = db.execute(
        select(ObjectImage).where(ObjectImage.id == image_id, ObjectImage.object_id == object_id)
    ).scalar_one_or_none()
    if image is None:
        raise HTTPException(status_code=404, detail="Image not found.")

    preview_path = ensure_image_preview(request.app.state.config, image.file_path)
    if not preview_path.is_file():
        raise HTTPException(status_code=404, detail="Image file not found on disk.")

    media_type = "image/jpeg" if preview_path.suffix.lower() == ".jpg" else (image.mime_type or "image/jpeg")
    return FileResponse(
        path=str(preview_path),
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )


@router.post("/objects/{object_id}/images")
async def upload_object_image_route(
    request: Request,
    object_id: int,
    file: list[UploadFile] = File(...),
    caption: str = Form(""),
    make_primary: bool = Form(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_or_404(db, object_id)
    valid_uploads = [u for u in file if u and (u.filename or "").strip()]
    if not valid_uploads:
        qs = urlencode({"err": "Please choose at least one image file."})
        return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)

    effective_caption = caption if len(valid_uploads) == 1 else ""
    uploaded_records: list[ObjectImage] = []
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
                caption=effective_caption,
                make_primary=(make_primary and len(uploaded_records) == 0),
                user=current_user,
            )
            uploaded_records.append(record)
        except ValueError as exc:
            errors.append(f"{upload.filename or 'image'}: {exc}")

    if not uploaded_records:
        qs = urlencode({"err": "; ".join(errors) or "Could not upload image(s)."})
        return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)

    msg_key = "images_added" if len(uploaded_records) > 1 else "image_added"
    params: dict[str, str] = {"img": str(uploaded_records[0].id), "msg": msg_key}
    if errors:
        params["err"] = "; ".join(errors)
    return RedirectResponse(url=f"/objects/{object_id}?{urlencode(params)}", status_code=303)


@router.post("/objects/{object_id}/images/{image_id}/primary")
def set_primary_image_route(
    object_id: int,
    image_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_or_404(db, object_id)
    try:
        set_primary_image(db, obj=obj, image_id=image_id, user=current_user)
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)
    return RedirectResponse(url=f"/objects/{object_id}?img={image_id}&msg=image_updated", status_code=303)


@router.post("/objects/{object_id}/images/reorder-list")
def reorder_images_list_route(
    object_id: int,
    order: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_or_404(db, object_id)
    by_id = {im.id: im for im in obj.images}
    ordered_ids = [int(x) for x in order.split(",") if x.strip().isdigit() and int(x) in by_id]
    remaining = [im.id for im in sorted(obj.images, key=lambda i: (i.sort_order, i.id)) if im.id not in ordered_ids]
    for idx, img_id in enumerate(ordered_ids + remaining):
        by_id[img_id].sort_order = idx
        by_id[img_id].is_primary = (idx == 0)
    db.commit()
    return {"ok": True}


@router.post("/objects/{object_id}/images/{image_id}/reorder")
def reorder_image_route(
    object_id: int,
    image_id: int,
    direction: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_or_404(db, object_id)
    try:
        reorder_object_image(db, obj=obj, image_id=image_id, direction=direction, user=current_user)
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)
    return RedirectResponse(url=f"/objects/{object_id}?img={image_id}&msg=image_updated", status_code=303)


@router.post("/objects/{object_id}/images/{image_id}/caption")
def update_image_caption_route(
    object_id: int,
    image_id: int,
    caption: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_or_404(db, object_id)
    try:
        update_image_caption(db, obj=obj, image_id=image_id, caption=caption, user=current_user)
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)
    return RedirectResponse(url=f"/objects/{object_id}?img={image_id}&msg=image_updated", status_code=303)


@router.post("/objects/{object_id}/images/{image_id}/delete")
def delete_image_route(
    request: Request,
    object_id: int,
    image_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_or_404(db, object_id)
    try:
        delete_object_image(db, request.app.state.config, obj=obj, image_id=image_id, user=current_user)
    except ValueError as exc:
        qs = urlencode({"err": str(exc)})
        return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)
    return RedirectResponse(url=f"/objects/{object_id}?msg=image_deleted", status_code=303)


@router.post("/objects/{object_id}/documents")
async def upload_object_document_route(
    request: Request,
    object_id: int,
    file: UploadFile = File(...),
    title: str = Form(""),
    doc_type: str = Form("Condition report"),
    condition_report_id: str = Form(""),
    custody_receipt_id: str = Form(""),
    treatment_record_id: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_or_404(db, object_id)
    parsed_cr_id = int(condition_report_id.strip()) if condition_report_id.strip().isdigit() else None
    parsed_rec_id = int(custody_receipt_id.strip()) if custody_receipt_id.strip().isdigit() else None
    parsed_tr_id = int(treatment_record_id.strip()) if treatment_record_id.strip().isdigit() else None
    try:
        await add_object_document_from_upload(
            db,
            request.app.state.config,
            obj=obj,
            upload_file=file,
            title=title,
            doc_type=doc_type,
            condition_report_id=parsed_cr_id,
            custody_receipt_id=parsed_rec_id,
            treatment_record_id=parsed_tr_id,
            user=current_user,
        )
    except ValueError as exc:
        qs = urlencode({"tab": "documents", "err": str(exc)})
        return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)
    return RedirectResponse(url=f"/objects/{object_id}?tab=documents&msg=doc_added", status_code=303)


@router.post("/objects/{object_id}/documents/{doc_id}/delete")
def delete_document_route(
    request: Request,
    object_id: int,
    doc_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    obj = _load_object_or_404(db, object_id)
    try:
        delete_object_document(db, request.app.state.config, obj=obj, doc_id=doc_id, user=current_user)
    except ValueError as exc:
        qs = urlencode({"tab": "documents", "err": str(exc)})
        return RedirectResponse(url=f"/objects/{object_id}?{qs}", status_code=303)
    return RedirectResponse(url=f"/objects/{object_id}?tab=documents&msg=doc_deleted", status_code=303)


@router.get("/objects/{object_id}/label", response_class=HTMLResponse)
def object_print_label_page(
    request: Request,
    object_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    obj = _load_object_or_404(db, object_id)
    images = sorted(obj.images, key=lambda im: (im.sort_order, im.id))
    primary_image = next((im for im in images if im.is_primary), images[0] if images else None)
    return request.app.state.templates.TemplateResponse(
        request,
        "objects/label.html",
        {
            **_base_context(db, current_user),
            "obj": obj,
            "primary_image": primary_image,
        },
    )
