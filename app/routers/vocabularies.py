"""Optional Controlled Vocabularies module router (/vocabularies)."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.models import User, Vocabulary, VocabularyTerm
from app.modules import get_enabled_modules, is_module_enabled
from app.security import get_db, require_admin, require_user
from app.services.media_service import read_upload_bounded
from app.services.setup_service import get_setting, is_setup_completed
from app.services.vocabulary_service import (
    add_term,
    create_vocabulary,
    delete_term,
    delete_vocabulary,
    ensure_default_vocabularies,
    import_terms_csv,
    list_linkable_fields,
    list_linked_field_owners,
    list_recent_vocab_merges,
    list_terms_tree,
    list_vocabularies_with_counts,
    merge_or_replace_object_value,
    scan_uncontrolled_values,
    suggest_terms_for_field,
    undo_vocabulary_merge,
    update_term,
    update_vocabulary,
)

router = APIRouter()

MAX_VOCAB_CSV_BYTES = 20 * 1024 * 1024  # 20 MB

_FLASH_MESSAGES: dict[str, str] = {
    "vocab_created": "Vocabulary created.",
    "vocab_updated": "Vocabulary settings updated.",
    "vocab_deleted": "Vocabulary deleted. Existing object text values were preserved.",
    "term_added": "Term added.",
    "term_updated": "Term updated.",
    "term_deleted": "Term deleted.",
    "term_adopted": "Value adopted as an approved vocabulary term.",
    "merged": "Merged uncontrolled value across matching objects.",
    "merge_undone": "Undid vocabulary merge and restored prior object values.",
    "imported": "Imported vocabulary terms from CSV.",
}


def _require_vocabularies_enabled(db: Session) -> None:
    if not is_module_enabled(db, "vocabularies"):
        raise HTTPException(
            status_code=404,
            detail="Controlled Vocabularies module is not enabled.",
        )


def _redirect_vocab(vocab_id: int | None, *, msg: str = "", err: str = "") -> RedirectResponse:
    params: dict[str, str] = {}
    if vocab_id is not None:
        params["id"] = str(vocab_id)
    if msg:
        params["msg"] = msg
    if err:
        params["err"] = err
    qs = urlencode(params)
    return RedirectResponse(url=f"/vocabularies?{qs}" if qs else "/vocabularies", status_code=303)


def _parse_optional_int(raw: str | None) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    if not s.isdigit():
        return None
    return int(s)


@router.get("/vocabularies", response_class=HTMLResponse)
def vocabularies_page(
    request: Request,
    id: int | None = None,
    q: str = "",
    msg: str = "",
    err: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    _require_vocabularies_enabled(db)
    ensure_default_vocabularies(db)

    vocab_list = list_vocabularies_with_counts(db)
    selected: Vocabulary | None = None
    if id is not None:
        selected = db.get(Vocabulary, id)
    if selected is None and vocab_list:
        selected = db.get(Vocabulary, vocab_list[0]["id"])

    selected_meta = next((v for v in vocab_list if selected and v["id"] == selected.id), None)
    terms = list_terms_tree(db, selected, q=q) if selected else []
    all_terms_for_parent = list_terms_tree(db, selected, q="") if selected else []
    uncontrolled = scan_uncontrolled_values(db, selected) if selected else []
    recent_merges = list_recent_vocab_merges(db, selected.id) if selected else []

    return request.app.state.templates.TemplateResponse(
        request,
        "vocabularies/index.html",
        {
            "current_user": current_user,
            "active_tab": "settings",
            "settings_section": "vocabularies",
            "institution_name": get_setting(db, "institution_name", "Shoebox"),
            "last_backup_label": get_setting(db, "last_backup_at", ""),
            "enabled_modules": get_enabled_modules(db),
            "vocab_list": vocab_list,
            "selected": selected,
            "selected_meta": selected_meta,
            "terms": terms,
            "all_terms_for_parent": all_terms_for_parent,
            "uncontrolled": uncontrolled,
            "recent_merges": recent_merges,
            "controlled_fields": list_linkable_fields(db),
            "linked_field_owners": list_linked_field_owners(db),
            "filter_q": q,
            "flash_message": _FLASH_MESSAGES.get(msg, ""),
            "error_message": err,
        },
    )


@router.get("/vocabularies/suggest")
def suggest_vocabulary_terms(
    field: str = "",
    q: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_module_enabled(db, "vocabularies"):
        return {"items": []}
    return {"items": suggest_terms_for_field(db, field_name=field, q=q)}


@router.post("/vocabularies/new")
def create_vocabulary_route(
    name: str = Form(...),
    target_field: str = Form(""),
    create_custom_field: str | None = Form(None),
    mode: str = Form("suggested"),
    description: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    _require_vocabularies_enabled(db)
    try:
        vocab = create_vocabulary(
            db,
            name=name,
            target_field=target_field,
            create_custom_field=(create_custom_field == "true"),
            mode=mode,
            description=description,
            user=current_user,
        )
    except ValueError as exc:
        return _redirect_vocab(None, err=str(exc))
    return _redirect_vocab(vocab.id, msg="vocab_created")


@router.post("/vocabularies/{vocab_id}/edit")
def edit_vocabulary_route(
    vocab_id: int,
    name: str = Form(...),
    target_field: str = Form(""),
    mode: str = Form("suggested"),
    description: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    _require_vocabularies_enabled(db)
    vocab = db.get(Vocabulary, vocab_id)
    if vocab is None:
        raise HTTPException(status_code=404, detail="Vocabulary not found.")
    try:
        update_vocabulary(
            db,
            vocab,
            name=name,
            target_field=target_field,
            mode=mode,
            description=description,
            user=current_user,
        )
    except ValueError as exc:
        return _redirect_vocab(vocab.id, err=str(exc))
    return _redirect_vocab(vocab.id, msg="vocab_updated")


@router.post("/vocabularies/{vocab_id}/delete")
def delete_vocabulary_route(
    vocab_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    _require_vocabularies_enabled(db)
    vocab = db.get(Vocabulary, vocab_id)
    if vocab is None:
        raise HTTPException(status_code=404, detail="Vocabulary not found.")
    delete_vocabulary(db, vocab, user=current_user)
    return _redirect_vocab(None, msg="vocab_deleted")


@router.post("/vocabularies/{vocab_id}/terms")
def add_term_route(
    vocab_id: int,
    term: str = Form(...),
    parent_id: str = Form(""),
    code: str = Form(""),
    synonyms: str = Form(""),
    scope_note: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    _require_vocabularies_enabled(db)
    vocab = db.get(Vocabulary, vocab_id)
    if vocab is None:
        raise HTTPException(status_code=404, detail="Vocabulary not found.")
    try:
        add_term(
            db,
            vocab=vocab,
            term=term,
            parent_id=_parse_optional_int(parent_id),
            code=code,
            synonyms=synonyms,
            scope_note=scope_note,
            user=current_user,
        )
    except ValueError as exc:
        return _redirect_vocab(vocab.id, err=str(exc))
    return _redirect_vocab(vocab.id, msg="term_added")


@router.post("/vocabularies/{vocab_id}/terms/{term_id}/edit")
def edit_term_route(
    vocab_id: int,
    term_id: int,
    term: str = Form(...),
    parent_id: str = Form(""),
    code: str = Form(""),
    synonyms: str = Form(""),
    scope_note: str = Form(""),
    is_active: str = Form("true"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    _require_vocabularies_enabled(db)
    row = db.get(VocabularyTerm, term_id)
    if row is None or row.vocabulary_id != vocab_id:
        raise HTTPException(status_code=404, detail="Term not found.")
    try:
        update_term(
            db,
            row,
            term=term,
            parent_id=_parse_optional_int(parent_id),
            code=code,
            synonyms=synonyms,
            scope_note=scope_note,
            is_active=is_active == "true",
            user=current_user,
        )
    except ValueError as exc:
        return _redirect_vocab(vocab_id, err=str(exc))
    return _redirect_vocab(vocab_id, msg="term_updated")


@router.post("/vocabularies/{vocab_id}/terms/{term_id}/delete")
def delete_term_route(
    vocab_id: int,
    term_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    _require_vocabularies_enabled(db)
    row = db.get(VocabularyTerm, term_id)
    if row is None or row.vocabulary_id != vocab_id:
        raise HTTPException(status_code=404, detail="Term not found.")
    delete_term(db, row, user=current_user)
    return _redirect_vocab(vocab_id, msg="term_deleted")


@router.post("/vocabularies/{vocab_id}/import")
async def import_terms_csv_route(
    vocab_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    _require_vocabularies_enabled(db)
    vocab = db.get(Vocabulary, vocab_id)
    if vocab is None:
        raise HTTPException(status_code=404, detail="Vocabulary not found.")
    try:
        raw = await read_upload_bounded(file, MAX_VOCAB_CSV_BYTES, label="Vocabulary CSV")
        import_terms_csv(db, vocab=vocab, raw_bytes=raw, user=current_user)
    except ValueError as exc:
        return _redirect_vocab(vocab.id, err=str(exc))
    return _redirect_vocab(vocab.id, msg="imported")


@router.post("/vocabularies/{vocab_id}/adopt")
def adopt_uncontrolled_value_route(
    vocab_id: int,
    source_value: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    _require_vocabularies_enabled(db)
    vocab = db.get(Vocabulary, vocab_id)
    if vocab is None:
        raise HTTPException(status_code=404, detail="Vocabulary not found.")
    try:
        add_term(db, vocab=vocab, term=source_value, user=current_user)
    except ValueError as exc:
        return _redirect_vocab(vocab.id, err=str(exc))
    return _redirect_vocab(vocab.id, msg="term_adopted")


@router.post("/vocabularies/{vocab_id}/merge")
def merge_uncontrolled_value_route(
    vocab_id: int,
    source_value: str = Form(...),
    target_term_id: int = Form(...),
    save_as_synonym: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    _require_vocabularies_enabled(db)
    vocab = db.get(Vocabulary, vocab_id)
    if vocab is None:
        raise HTTPException(status_code=404, detail="Vocabulary not found.")
    target = db.get(VocabularyTerm, target_term_id)
    if target is None or target.vocabulary_id != vocab.id:
        return _redirect_vocab(vocab.id, err="Selected target term was not found.")
    try:
        merge_or_replace_object_value(
            db,
            vocab=vocab,
            source_value=source_value,
            target_term=target,
            save_as_synonym=save_as_synonym == "true",
            user=current_user,
        )
    except ValueError as exc:
        return _redirect_vocab(vocab.id, err=str(exc))
    return _redirect_vocab(vocab.id, msg="merged")


@router.post("/vocabularies/{vocab_id}/merge/{batch_id}/undo")
def undo_vocabulary_merge_route(
    vocab_id: int,
    batch_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    _require_vocabularies_enabled(db)
    vocab = db.get(Vocabulary, vocab_id)
    if vocab is None:
        raise HTTPException(status_code=404, detail="Vocabulary not found.")
    try:
        undo_vocabulary_merge(db, vocab=vocab, batch_id=batch_id, user=current_user)
    except (LookupError, ValueError) as exc:
        return _redirect_vocab(vocab.id, err=str(exc))
    return _redirect_vocab(vocab.id, msg="merge_undone")
