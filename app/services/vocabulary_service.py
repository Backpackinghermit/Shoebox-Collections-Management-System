"""Controlled vocabulary management, hierarchy, CSV import, and term cleanup service."""

from __future__ import annotations

import csv
import io
import json
import re
import uuid
from collections import Counter
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    AuditLog,
    CollectionObject,
    CustomFieldDefinition,
    CustomFieldValue,
    User,
    Vocabulary,
    VocabularyTerm,
    utcnow,
)
from app.modules import is_module_enabled
from app.services.audit_service import log_audit_event
from app.services.object_service import create_custom_field_definition

CONTROLLED_OBJECT_FIELDS: list[tuple[str, str, bool]] = [
    # (field_key, display_label, is_multi_value_comma_separated)
    ("object_type", "Object Type", False),
    ("medium", "Materials / Medium", True),
    ("keywords", "Keywords", True),
    ("maker", "Maker / Culture", False),
    ("condition", "Condition", False),
    ("credit_line", "Credit Line", False),
]
CONTROLLED_FIELD_MAP: dict[str, tuple[str, bool]] = {
    k: (label, is_multi) for k, label, is_multi in CONTROLLED_OBJECT_FIELDS
}
CUSTOM_FIELD_PREFIX = "custom:"


def _parse_custom_field_id(target_field: str | None) -> int | None:
    if not target_field or not target_field.startswith(CUSTOM_FIELD_PREFIX):
        return None
    raw_id = target_field[len(CUSTOM_FIELD_PREFIX) :]
    return int(raw_id) if raw_id.isdigit() else None


def list_linkable_fields(db: Session) -> list[tuple[str, str, bool]]:
    """Return built-in text fields plus all admin-defined custom text fields."""
    items = list(CONTROLLED_OBJECT_FIELDS)
    custom_defs = list(
        db.execute(
            select(CustomFieldDefinition)
            .where(CustomFieldDefinition.field_type == "text")
            .order_by(CustomFieldDefinition.sort_order.asc(), CustomFieldDefinition.label.asc())
        )
        .scalars()
        .all()
    )
    for cf in custom_defs:
        items.append((f"{CUSTOM_FIELD_PREFIX}{cf.id}", f"{cf.label} (custom field)", False))
    return items


def get_field_metadata(db: Session, target_field: str | None) -> tuple[str, bool] | None:
    """Resolve (display_label, is_multi_value) for a built-in or custom:<id> target field."""
    if not target_field:
        return None
    if target_field in CONTROLLED_FIELD_MAP:
        return CONTROLLED_FIELD_MAP[target_field]
    cf_id = _parse_custom_field_id(target_field)
    if cf_id is not None:
        cf = db.get(CustomFieldDefinition, cf_id)
        if cf is not None and cf.field_type == "text":
            return (f"{cf.label} (custom field)", False)
    return None

DEFAULT_VOCABULARIES: list[dict[str, Any]] = [
    {
        "vocab_key": "object_type",
        "name": "Object Types",
        "target_field": "object_type",
        "mode": "suggested",
        "description": "Approved object classifications (e.g. Chenhall Nomenclature terms such as Quilt, Ceramic, Photograph).",
        "sort_order": 1,
    },
    {
        "vocab_key": "medium",
        "name": "Materials / Medium",
        "target_field": "medium",
        "mode": "suggested",
        "description": "Standardized material and technique terms (e.g. Cotton, Earthenware, Silver gelatin print).",
        "sort_order": 2,
    },
    {
        "vocab_key": "keywords",
        "name": "Keywords",
        "target_field": "keywords",
        "mode": "suggested",
        "description": "Controlled subject and descriptive tags for consistent searching across records.",
        "sort_order": 3,
    },
]

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(value: str) -> str:
    slug = _SLUG_RE.sub("_", (value or "").strip().lower()).strip("_")
    return slug[:72] or "vocabulary"


def _split_csv_tokens(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [tok.strip() for tok in raw.split(",") if tok.strip()]


def _join_csv_tokens(tokens: list[str]) -> str | None:
    seen: set[str] = set()
    cleaned: list[str] = []
    for tok in tokens:
        t = tok.strip()
        if not t:
            continue
        low = t.lower()
        if low not in seen:
            seen.add(low)
            cleaned.append(t)
    return ", ".join(cleaned) if cleaned else None


def ensure_default_vocabularies(db: Session) -> None:
    """Create the three standard starter vocabularies if none of them exist yet."""
    existing_keys = set(db.execute(select(Vocabulary.vocab_key)).scalars().all())
    added = False
    for spec in DEFAULT_VOCABULARIES:
        if spec["vocab_key"] not in existing_keys:
            db.add(Vocabulary(**spec))
            added = True
    if added:
        db.commit()


def list_vocabularies_with_counts(db: Session) -> list[dict[str, Any]]:
    """Return all vocabularies ordered by sort_order/name with term counts."""
    rows = db.execute(
        select(Vocabulary, func.count(VocabularyTerm.id))
        .outerjoin(VocabularyTerm, VocabularyTerm.vocabulary_id == Vocabulary.id)
        .group_by(Vocabulary.id)
        .order_by(Vocabulary.sort_order.asc(), Vocabulary.name.asc())
    ).all()
    items: list[dict[str, Any]] = []
    for vocab, count in rows:
        field_info = get_field_metadata(db, vocab.target_field)
        items.append(
            {
                "id": vocab.id,
                "vocab_key": vocab.vocab_key,
                "name": vocab.name,
                "target_field": vocab.target_field,
                "target_field_label": field_info[0] if field_info else None,
                "is_multi_value": field_info[1] if field_info else False,
                "mode": vocab.mode,
                "description": vocab.description,
                "term_count": int(count),
            }
        )
    return items


def list_linked_field_owners(db: Session) -> dict[str, tuple[int, str]]:
    """Return {target_field: (vocab_id, vocab_name)} for fields already linked to a vocabulary."""
    rows = db.execute(
        select(Vocabulary.target_field, Vocabulary.id, Vocabulary.name).where(
            Vocabulary.target_field.is_not(None)
        )
    ).all()
    return {str(tf): (int(vid), str(vname)) for tf, vid, vname in rows if tf}


def _ensure_target_field_available(
    db: Session,
    target_field: str | None,
    *,
    exclude_vocab_id: int | None = None,
) -> None:
    """Enforce that at most one vocabulary may be linked to a given object field."""
    if not target_field:
        return
    stmt = select(Vocabulary).where(Vocabulary.target_field == target_field)
    if exclude_vocab_id is not None:
        stmt = stmt.where(Vocabulary.id != exclude_vocab_id)
    existing = db.execute(stmt).scalar_one_or_none()
    if existing is not None:
        meta = get_field_metadata(db, target_field)
        label = meta[0] if meta else target_field
        raise ValueError(
            f"'{label}' is already linked to vocabulary '{existing.name}'. "
            "Each field can only have one linked vocabulary."
        )


def create_vocabulary(
    db: Session,
    *,
    name: str,
    target_field: str | None = None,
    create_custom_field: bool = False,
    mode: str = "suggested",
    description: str | None = None,
    user: User | None = None,
) -> Vocabulary:
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Vocabulary name is required.")

    clean_field = (target_field or "").strip() or None
    if create_custom_field:
        cf = create_custom_field_definition(
            db,
            label=clean_name[:120],
            field_type="text",
            show_in_table=False,
            user=user,
        )
        clean_field = f"{CUSTOM_FIELD_PREFIX}{cf.id}"
    elif clean_field and get_field_metadata(db, clean_field) is None:
        raise ValueError(f"Unsupported target field '{clean_field}'.")
    _ensure_target_field_available(db, clean_field)

    clean_mode = (mode or "suggested").strip().lower()
    if clean_mode not in ("suggested", "strict"):
        clean_mode = "suggested"

    base_key = _slugify(clean_name)
    vocab_key = base_key
    suffix = 2
    while db.execute(select(Vocabulary.id).where(Vocabulary.vocab_key == vocab_key)).scalar_one_or_none() is not None:
        vocab_key = f"{base_key}_{suffix}"
        suffix += 1

    max_order = db.execute(select(func.max(Vocabulary.sort_order))).scalar_one() or 0
    vocab = Vocabulary(
        vocab_key=vocab_key,
        name=clean_name[:120],
        target_field=clean_field,
        mode=clean_mode,
        description=(description or "").strip() or None,
        sort_order=int(max_order) + 1,
    )
    db.add(vocab)
    db.flush()
    log_audit_event(
        db,
        user=user,
        entity_type="vocabulary",
        entity_id=vocab.id,
        action="create",
        summary=f"Created vocabulary '{vocab.name}'",
    )
    db.commit()
    db.refresh(vocab)
    return vocab


def update_vocabulary(
    db: Session,
    vocab: Vocabulary,
    *,
    name: str,
    target_field: str | None,
    mode: str,
    description: str | None,
    user: User | None = None,
) -> Vocabulary:
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Vocabulary name is required.")
    clean_field = (target_field or "").strip() or None
    if clean_field and get_field_metadata(db, clean_field) is None:
        raise ValueError(f"Unsupported target field '{clean_field}'.")
    _ensure_target_field_available(db, clean_field, exclude_vocab_id=vocab.id)
    clean_mode = (mode or "suggested").strip().lower()
    if clean_mode not in ("suggested", "strict"):
        clean_mode = "suggested"

    vocab.name = clean_name[:120]
    vocab.target_field = clean_field
    vocab.mode = clean_mode
    vocab.description = (description or "").strip() or None
    log_audit_event(
        db,
        user=user,
        entity_type="vocabulary",
        entity_id=vocab.id,
        action="update",
        summary=f"Updated vocabulary '{vocab.name}' (mode: {vocab.mode})",
    )
    db.commit()
    db.refresh(vocab)
    return vocab


def delete_vocabulary(db: Session, vocab: Vocabulary, *, user: User | None = None) -> None:
    name = vocab.name
    vid = vocab.id
    db.delete(vocab)
    log_audit_event(
        db,
        user=user,
        entity_type="vocabulary",
        entity_id=vid,
        action="delete",
        summary=f"Deleted vocabulary '{name}' (object text values preserved)",
    )
    db.commit()


def _would_create_cycle(db: Session, term_id: int, candidate_parent_id: int | None) -> bool:
    if candidate_parent_id is None:
        return False
    cur_id: int | None = candidate_parent_id
    visited: set[int] = set()
    while cur_id is not None:
        if cur_id == term_id or cur_id in visited:
            return True
        visited.add(cur_id)
        parent_row = db.execute(
            select(VocabularyTerm.parent_id).where(VocabularyTerm.id == cur_id)
        ).scalar_one_or_none()
        cur_id = parent_row
    return False


def add_term(
    db: Session,
    *,
    vocab: Vocabulary,
    term: str,
    parent_id: int | None = None,
    code: str | None = None,
    synonyms: str | None = None,
    scope_note: str | None = None,
    user: User | None = None,
) -> VocabularyTerm:
    clean_term = (term or "").strip()
    if not clean_term:
        raise ValueError("Term name is required.")

    dup = db.execute(
        select(VocabularyTerm).where(
            VocabularyTerm.vocabulary_id == vocab.id,
            func.lower(VocabularyTerm.term) == clean_term.lower(),
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise ValueError(f"Term '{clean_term}' already exists in '{vocab.name}'.")

    if parent_id is not None:
        parent = db.get(VocabularyTerm, parent_id)
        if parent is None or parent.vocabulary_id != vocab.id:
            raise ValueError("Selected parent term does not belong to this vocabulary.")

    clean_synonyms = _join_csv_tokens(_split_csv_tokens(synonyms))
    row = VocabularyTerm(
        vocabulary_id=vocab.id,
        term=clean_term[:200],
        parent_id=parent_id,
        code=(code or "").strip()[:80] or None,
        synonyms=clean_synonyms[:500] if clean_synonyms else None,
        scope_note=(scope_note or "").strip() or None,
        is_active=True,
    )
    db.add(row)
    db.flush()
    log_audit_event(
        db,
        user=user,
        entity_type="vocabulary",
        entity_id=vocab.id,
        action="add_term",
        summary=f"Added term '{row.term}' to '{vocab.name}'",
    )
    db.commit()
    db.refresh(row)
    return row


def update_term(
    db: Session,
    row: VocabularyTerm,
    *,
    term: str,
    parent_id: int | None = None,
    code: str | None = None,
    synonyms: str | None = None,
    scope_note: str | None = None,
    is_active: bool = True,
    user: User | None = None,
) -> VocabularyTerm:
    clean_term = (term or "").strip()
    if not clean_term:
        raise ValueError("Term name is required.")

    dup = db.execute(
        select(VocabularyTerm).where(
            VocabularyTerm.vocabulary_id == row.vocabulary_id,
            VocabularyTerm.id != row.id,
            func.lower(VocabularyTerm.term) == clean_term.lower(),
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise ValueError(f"Another term named '{clean_term}' already exists in this vocabulary.")

    if parent_id is not None:
        parent = db.get(VocabularyTerm, parent_id)
        if parent is None or parent.vocabulary_id != row.vocabulary_id:
            raise ValueError("Selected parent term does not belong to this vocabulary.")
        if _would_create_cycle(db, row.id, parent_id):
            raise ValueError("Cannot set a term as its own parent or descendant.")

    clean_synonyms = _join_csv_tokens(_split_csv_tokens(synonyms))
    row.term = clean_term[:200]
    row.parent_id = parent_id
    row.code = (code or "").strip()[:80] or None
    row.synonyms = clean_synonyms[:500] if clean_synonyms else None
    row.scope_note = (scope_note or "").strip() or None
    row.is_active = is_active
    log_audit_event(
        db,
        user=user,
        entity_type="vocabulary",
        entity_id=row.vocabulary_id,
        action="update_term",
        summary=f"Updated vocabulary term '{row.term}'",
    )
    db.commit()
    db.refresh(row)
    return row


def delete_term(db: Session, row: VocabularyTerm, *, user: User | None = None) -> None:
    term_name = row.term
    vocab_id = row.vocabulary_id
    db.delete(row)
    log_audit_event(
        db,
        user=user,
        entity_type="vocabulary",
        entity_id=vocab_id,
        action="delete_term",
        summary=f"Deleted vocabulary term '{term_name}'",
    )
    db.commit()


def _count_field_usage(db: Session, target_field: str | None) -> Counter[str]:
    """Count lowercase occurrences of values in `objects.<target_field>` or a custom text field."""
    counts: Counter[str] = Counter()
    if not target_field:
        return counts
    cf_id = _parse_custom_field_id(target_field)
    if cf_id is not None:
        for (raw_val,) in db.execute(
            select(CustomFieldValue.value_text).where(
                CustomFieldValue.field_id == cf_id,
                CustomFieldValue.value_text.is_not(None),
            )
        ).all():
            stripped = str(raw_val or "").strip()
            if stripped:
                counts[stripped.lower()] += 1
        return counts
    if target_field not in CONTROLLED_FIELD_MAP:
        return counts
    col = getattr(CollectionObject, target_field, None)
    if col is None:
        return counts
    is_multi = CONTROLLED_FIELD_MAP[target_field][1]
    for (raw_val,) in db.execute(select(col).where(col.is_not(None))).all():
        if not raw_val:
            continue
        if is_multi:
            for tok in _split_csv_tokens(str(raw_val)):
                counts[tok.lower()] += 1
        else:
            stripped = str(raw_val).strip()
            if stripped:
                counts[stripped.lower()] += 1
    return counts


def list_terms_tree(db: Session, vocab: Vocabulary, *, q: str = "") -> list[dict[str, Any]]:
    """Return terms ordered hierarchically with depth, full_path, and live object usage count."""
    all_terms = list(
        db.execute(
            select(VocabularyTerm)
            .where(VocabularyTerm.vocabulary_id == vocab.id)
            .order_by(VocabularyTerm.term.asc())
        )
        .scalars()
        .all()
    )
    by_id = {t.id: t for t in all_terms}
    children: dict[int | None, list[VocabularyTerm]] = {}
    for t in all_terms:
        pid = t.parent_id if t.parent_id in by_id else None
        children.setdefault(pid, []).append(t)
    for group in children.values():
        group.sort(key=lambda item: item.term.lower())

    usage_counts = _count_field_usage(db, vocab.target_field)
    query_low = (q or "").strip().lower()
    ordered: list[dict[str, Any]] = []
    visited: set[int] = set()

    def _walk(node: VocabularyTerm, depth: int, ancestors: list[str]) -> None:
        if node.id in visited:
            return
        visited.add(node.id)
        path_parts = [*ancestors, node.term]
        full_path = " > ".join(path_parts)
        haystack = f"{node.term} {node.code or ''} {node.synonyms or ''} {node.scope_note or ''} {full_path}".lower()
        if not query_low or query_low in haystack:
            ordered.append(
                {
                    "id": node.id,
                    "term": node.term,
                    "parent_id": node.parent_id,
                    "code": node.code,
                    "synonyms": node.synonyms,
                    "scope_note": node.scope_note,
                    "is_active": node.is_active,
                    "depth": depth,
                    "full_path": full_path,
                    "usage_count": usage_counts.get(node.term.lower(), 0),
                }
            )
        for child in children.get(node.id, []):
            _walk(child, depth + 1, path_parts)

    for root in children.get(None, []):
        _walk(root, 0, [])
    # Safety net for any orphaned cycles
    for t in all_terms:
        if t.id not in visited:
            _walk(t, 0, [])
    return ordered


def scan_uncontrolled_values(db: Session, vocab: Vocabulary, *, limit: int = 100) -> list[dict[str, Any]]:
    """Find distinct values used on `objects.<target_field>` or a linked custom text field not yet approved."""
    if not vocab.target_field or get_field_metadata(db, vocab.target_field) is None:
        return []

    approved_lower = {
        str(t).strip().lower()
        for (t,) in db.execute(
            select(VocabularyTerm.term).where(VocabularyTerm.vocabulary_id == vocab.id)
        ).all()
    }
    raw_counts: Counter[str] = Counter()
    samples_by_val: dict[str, list[str]] = {}

    def _record_hit(val_str: str, acc: str, title: str) -> None:
        raw_counts[val_str] += 1
        bucket = samples_by_val.setdefault(val_str, [])
        label = f"{acc} — {title}"
        if len(bucket) < 5 and label not in bucket:
            bucket.append(label)

    cf_id = _parse_custom_field_id(vocab.target_field)
    if cf_id is not None:
        for acc, title, raw_val in db.execute(
            select(
                CollectionObject.accession_number,
                CollectionObject.title,
                CustomFieldValue.value_text,
            )
            .join(CollectionObject, CollectionObject.id == CustomFieldValue.object_id)
            .where(
                CustomFieldValue.field_id == cf_id,
                CustomFieldValue.value_text.is_not(None),
            )
            .order_by(CollectionObject.accession_number.asc())
        ).all():
            tok = str(raw_val or "").strip()
            if tok and tok.lower() not in approved_lower:
                _record_hit(tok, str(acc), str(title))
    else:
        col = getattr(CollectionObject, vocab.target_field, None)
        if col is None:
            return []
        is_multi = CONTROLLED_FIELD_MAP[vocab.target_field][1]
        for acc, title, raw_val in db.execute(
            select(CollectionObject.accession_number, CollectionObject.title, col)
            .where(col.is_not(None))
            .order_by(CollectionObject.accession_number.asc())
        ).all():
            if not raw_val:
                continue
            tokens = _split_csv_tokens(str(raw_val)) if is_multi else [str(raw_val).strip()]
            for tok in tokens:
                if not tok or tok.lower() in approved_lower:
                    continue
                _record_hit(tok, str(acc), str(title))

    return [
        {"value": val, "count": cnt, "samples": samples_by_val.get(val, [])}
        for val, cnt in raw_counts.most_common(limit)
    ]


def merge_or_replace_object_value(
    db: Session,
    *,
    vocab: Vocabulary,
    source_value: str,
    target_term: VocabularyTerm,
    save_as_synonym: bool = True,
    user: User | None = None,
) -> int:
    """Replace `source_value` with `target_term.term` across matching objects in one reversible audited batch."""
    if not vocab.target_field or get_field_metadata(db, vocab.target_field) is None:
        raise ValueError("This vocabulary is not linked to an object field.")
    if target_term.vocabulary_id != vocab.id:
        raise ValueError("Target term does not belong to this vocabulary.")
    src_clean = (source_value or "").strip()
    if not src_clean:
        raise ValueError("Source value is required.")

    batch_id = f"vocab-merge-{uuid.uuid4().hex[:12]}"
    updated_count = 0
    now = utcnow()
    cf_id = _parse_custom_field_id(vocab.target_field)
    if cf_id is not None:
        cf_rows = list(
            db.execute(
                select(CustomFieldValue).where(
                    CustomFieldValue.field_id == cf_id,
                    CustomFieldValue.value_text.is_not(None),
                )
            )
            .scalars()
            .all()
        )
        for cfv in cf_rows:
            if (cfv.value_text or "").strip() == src_clean:
                old_val = cfv.value_text
                new_val = target_term.term
                cfv.value_text = new_val
                obj = db.get(CollectionObject, cfv.object_id)
                if obj is not None:
                    obj.version += 1
                    obj.updated_at = now
                    if user is not None:
                        obj.updated_by = user.id
                    log_audit_event(
                        db,
                        user=user,
                        entity_type="object",
                        entity_id=obj.id,
                        action="vocab_merge_object",
                        batch_id=batch_id,
                        summary=f"Merged '{src_clean}' into '{new_val}' on {obj.accession_number}",
                        changes={
                            vocab.target_field: {"old": old_val, "new": new_val},
                            "_meta": {
                                "new_version": obj.version,
                                "target_field": vocab.target_field,
                                "vocab_id": vocab.id,
                            },
                        },
                    )
                updated_count += 1
    else:
        is_multi = CONTROLLED_FIELD_MAP[vocab.target_field][1]
        col = getattr(CollectionObject, vocab.target_field)
        rows = list(db.execute(select(CollectionObject).where(col.is_not(None))).scalars().all())
        for obj in rows:
            current = getattr(obj, vocab.target_field)
            if not current:
                continue
            if is_multi:
                tokens = _split_csv_tokens(str(current))
                replaced = False
                new_tokens: list[str] = []
                for tok in tokens:
                    if tok == src_clean:
                        new_tokens.append(target_term.term)
                        replaced = True
                    else:
                        new_tokens.append(tok)
                if replaced:
                    old_val = str(current)
                    new_val = _join_csv_tokens(new_tokens)
                    setattr(obj, vocab.target_field, new_val)
                    obj.version += 1
                    obj.updated_at = now
                    if user is not None:
                        obj.updated_by = user.id
                    log_audit_event(
                        db,
                        user=user,
                        entity_type="object",
                        entity_id=obj.id,
                        action="vocab_merge_object",
                        batch_id=batch_id,
                        summary=f"Merged '{src_clean}' into '{target_term.term}' on {obj.accession_number}",
                        changes={
                            vocab.target_field: {"old": old_val, "new": new_val},
                            "_meta": {
                                "new_version": obj.version,
                                "target_field": vocab.target_field,
                                "vocab_id": vocab.id,
                            },
                        },
                    )
                    updated_count += 1
            else:
                if str(current).strip() == src_clean:
                    old_val = str(current)
                    new_val = target_term.term
                    setattr(obj, vocab.target_field, new_val)
                    obj.version += 1
                    obj.updated_at = now
                    if user is not None:
                        obj.updated_by = user.id
                    log_audit_event(
                        db,
                        user=user,
                        entity_type="object",
                        entity_id=obj.id,
                        action="vocab_merge_object",
                        batch_id=batch_id,
                        summary=f"Merged '{src_clean}' into '{new_val}' on {obj.accession_number}",
                        changes={
                            vocab.target_field: {"old": old_val, "new": new_val},
                            "_meta": {
                                "new_version": obj.version,
                                "target_field": vocab.target_field,
                                "vocab_id": vocab.id,
                            },
                        },
                    )
                    updated_count += 1

    added_synonym: str | None = None
    if save_as_synonym and src_clean.lower() != target_term.term.lower():
        existing_syns = _split_csv_tokens(target_term.synonyms)
        if all(s.lower() != src_clean.lower() for s in existing_syns):
            existing_syns.append(src_clean)
            joined = _join_csv_tokens(existing_syns)
            target_term.synonyms = joined[:500] if joined else None
            added_synonym = src_clean

    log_audit_event(
        db,
        user=user,
        entity_type="vocabulary",
        entity_id=vocab.id,
        action="merge_term",
        batch_id=batch_id,
        summary=(
            f"Merged '{src_clean}' into '{target_term.term}' across {updated_count} object(s)"
        ),
        changes={
            "source_value": src_clean,
            "target_term": target_term.term,
            "target_term_id": target_term.id,
            "added_synonym": added_synonym,
            "updated_count": updated_count,
            "target_field": vocab.target_field,
        },
    )
    db.commit()
    return updated_count


def list_recent_vocab_merges(
    db: Session,
    vocab_id: int,
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Return recent merge batches for `vocab_id` with undo status."""
    rows = list(
        db.execute(
            select(AuditLog)
            .where(
                AuditLog.entity_type == "vocabulary",
                AuditLog.entity_id == str(vocab_id),
                AuditLog.batch_id.is_not(None),
                AuditLog.action.in_(["merge_term", "undo_merge_term"]),
            )
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(200)
        )
        .scalars()
        .all()
    )
    undone_batches = {r.batch_id for r in rows if r.action == "undo_merge_term" and r.batch_id}
    out: list[dict[str, Any]] = []
    for r in rows:
        if r.action != "merge_term" or not r.batch_id:
            continue
        meta: dict[str, Any] = {}
        if r.changes_json:
            try:
                parsed = json.loads(r.changes_json)
                if isinstance(parsed, dict):
                    meta = parsed
            except ValueError:
                pass
        out.append(
            {
                "batch_id": r.batch_id,
                "created_at": r.created_at,
                "username": r.username_snapshot,
                "summary": r.summary,
                "updated_count": int(meta.get("updated_count", 0)),
                "undone": r.batch_id in undone_batches,
            }
        )
        if len(out) >= limit:
            break
    return out


def undo_vocabulary_merge(
    db: Session,
    *,
    vocab: Vocabulary,
    batch_id: str,
    user: User | None = None,
) -> dict[str, Any]:
    """Undo a vocabulary merge batch, restoring prior values on objects unmodified since the merge."""
    summary_entry = db.execute(
        select(AuditLog).where(
            AuditLog.entity_type == "vocabulary",
            AuditLog.entity_id == str(vocab.id),
            AuditLog.batch_id == batch_id,
            AuditLog.action == "merge_term",
        )
    ).scalar_one_or_none()
    if summary_entry is None:
        raise LookupError("Vocabulary merge batch not found.")

    already_undone = db.execute(
        select(AuditLog.id)
        .where(
            AuditLog.entity_type == "vocabulary",
            AuditLog.batch_id == batch_id,
            AuditLog.action == "undo_merge_term",
        )
        .limit(1)
    ).first()
    if already_undone is not None:
        raise ValueError("This vocabulary merge has already been undone.")

    obj_entries = list(
        db.execute(
            select(AuditLog)
            .where(
                AuditLog.batch_id == batch_id,
                AuditLog.action == "vocab_merge_object",
            )
            .order_by(AuditLog.id.asc())
        )
        .scalars()
        .all()
    )

    restored_count = 0
    skipped_conflicts: list[dict[str, Any]] = []
    now = utcnow()

    for entry in obj_entries:
        if not entry.entity_id or not entry.changes_json:
            continue
        obj = db.get(CollectionObject, int(entry.entity_id))
        if obj is None:
            continue
        try:
            changes = json.loads(entry.changes_json)
        except ValueError:
            continue
        meta = changes.get("_meta") or {}
        expected_ver = meta.get("new_version")
        target_field = meta.get("target_field")
        if expected_ver is not None and obj.version != int(expected_ver):
            skipped_conflicts.append(
                {"id": obj.id, "accession_number": obj.accession_number, "title": obj.title}
            )
            continue
        if not target_field or target_field not in changes:
            continue

        old_val = changes[target_field].get("old")
        new_val = changes[target_field].get("new")
        cf_id = _parse_custom_field_id(target_field)
        if cf_id is not None:
            cfv = db.execute(
                select(CustomFieldValue).where(
                    CustomFieldValue.object_id == obj.id,
                    CustomFieldValue.field_id == cf_id,
                )
            ).scalar_one_or_none()
            if old_val is None or old_val == "":
                if cfv is not None:
                    db.delete(cfv)
            else:
                if cfv is None:
                    db.add(
                        CustomFieldValue(
                            object_id=obj.id,
                            field_id=cf_id,
                            value_text=str(old_val),
                        )
                    )
                else:
                    cfv.value_text = str(old_val)
        elif hasattr(obj, target_field):
            setattr(obj, target_field, old_val)
        else:
            continue

        obj.version += 1
        obj.updated_at = now
        if user is not None:
            obj.updated_by = user.id
        log_audit_event(
            db,
            user=user,
            entity_type="object",
            entity_id=obj.id,
            action="vocab_undo_object",
            batch_id=batch_id,
            summary=f"Undid vocabulary merge ({batch_id}) on {obj.accession_number}",
            changes={target_field: {"old": new_val, "new": old_val}},
        )
        restored_count += 1

    # Remove auto-added synonym from target term if recorded in the summary entry
    if summary_entry.changes_json:
        try:
            s_meta = json.loads(summary_entry.changes_json)
        except ValueError:
            s_meta = {}
        added_syn = s_meta.get("added_synonym")
        target_tid = s_meta.get("target_term_id")
        if added_syn and target_tid:
            t_row = db.get(VocabularyTerm, int(target_tid))
            if t_row is not None and t_row.vocabulary_id == vocab.id and t_row.synonyms:
                kept = [
                    s
                    for s in _split_csv_tokens(t_row.synonyms)
                    if s.lower() != str(added_syn).lower()
                ]
                t_row.synonyms = _join_csv_tokens(kept)

    log_audit_event(
        db,
        user=user,
        entity_type="vocabulary",
        entity_id=vocab.id,
        action="undo_merge_term",
        batch_id=batch_id,
        summary=(
            f"Undid vocabulary merge {batch_id} on '{vocab.name}' "
            f"({restored_count} restored, {len(skipped_conflicts)} skipped)"
        ),
    )
    db.commit()
    return {
        "batch_id": batch_id,
        "restored_count": restored_count,
        "skipped_conflicts": skipped_conflicts,
    }


def import_terms_csv(
    db: Session,
    *,
    vocab: Vocabulary,
    raw_bytes: bytes,
    user: User | None = None,
) -> dict[str, int]:
    """Import approved terms (and optional parent, code, synonyms, scope_note) from CSV."""
    if not raw_bytes:
        raise ValueError("Uploaded CSV file is empty.")
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw_bytes.decode("latin-1")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("CSV file has no header row.")

    norm_map = {name.strip().lower(): name for name in reader.fieldnames if name}
    term_col = norm_map.get("term") or norm_map.get("name") or norm_map.get("preferred_term")
    if not term_col:
        raise ValueError("CSV must include a 'term' (or 'name' / 'preferred_term') column.")
    parent_col = norm_map.get("parent") or norm_map.get("broader") or norm_map.get("parent_term")
    code_col = norm_map.get("code") or norm_map.get("id") or norm_map.get("notation")
    syn_col = norm_map.get("synonyms") or norm_map.get("alt_labels") or norm_map.get("alternate_terms")
    note_col = norm_map.get("scope_note") or norm_map.get("notes") or norm_map.get("definition")

    existing_by_lower: dict[str, VocabularyTerm] = {
        t.term.lower(): t
        for t in db.execute(
            select(VocabularyTerm).where(VocabularyTerm.vocabulary_id == vocab.id)
        )
        .scalars()
        .all()
    }

    parsed_rows = list(reader)
    created = 0
    skipped = 0
    pending_parents: list[tuple[VocabularyTerm, str]] = []

    for row in parsed_rows:
        t_val = (row.get(term_col) or "").strip()
        if not t_val:
            continue
        low = t_val.lower()
        if low in existing_by_lower:
            skipped += 1
            continue
        syns = _join_csv_tokens(_split_csv_tokens(row.get(syn_col))) if syn_col else None
        term_obj = VocabularyTerm(
            vocabulary_id=vocab.id,
            term=t_val[:200],
            code=((row.get(code_col) or "").strip()[:80] or None) if code_col else None,
            synonyms=syns[:500] if syns else None,
            scope_note=((row.get(note_col) or "").strip() or None) if note_col else None,
            is_active=True,
        )
        db.add(term_obj)
        db.flush()
        existing_by_lower[low] = term_obj
        created += 1
        if parent_col:
            p_val = (row.get(parent_col) or "").strip()
            if p_val:
                pending_parents.append((term_obj, p_val))

    linked_parents = 0
    for term_obj, p_val in pending_parents:
        parent_obj = existing_by_lower.get(p_val.lower())
        if parent_obj is not None and parent_obj.id != term_obj.id:
            if not _would_create_cycle(db, term_obj.id, parent_obj.id):
                term_obj.parent_id = parent_obj.id
                linked_parents += 1

    log_audit_event(
        db,
        user=user,
        entity_type="vocabulary",
        entity_id=vocab.id,
        action="import_terms",
        summary=(
            f"Imported {created} term(s) into '{vocab.name}' ({skipped} skipped, {linked_parents} parent link(s))"
        ),
    )
    db.commit()
    return {"created": created, "skipped": skipped, "linked_parents": linked_parents}


def get_object_field_datalist_terms(db: Session) -> dict[str, list[str]]:
    """Return {field_name: [preferred_terms]} for active vocabularies mapped to object fields."""
    vocabs = list(
        db.execute(select(Vocabulary).where(Vocabulary.target_field.is_not(None))).scalars().all()
    )
    result: dict[str, list[str]] = {}
    for vocab in vocabs:
        if not vocab.target_field:
            continue
        terms = list(
            db.execute(
                select(VocabularyTerm.term)
                .where(
                    VocabularyTerm.vocabulary_id == vocab.id,
                    VocabularyTerm.is_active.is_(True),
                )
                .order_by(VocabularyTerm.term.asc())
            )
            .scalars()
            .all()
        )
        if terms:
            result.setdefault(vocab.target_field, []).extend(terms)
    return result


def suggest_terms_for_field(db: Session, *, field_name: str, q: str = "", limit: int = 25) -> list[dict[str, str]]:
    """Suggest preferred terms (matching term or synonyms) for a target object field."""
    vocabs = list(
        db.execute(select(Vocabulary).where(Vocabulary.target_field == field_name)).scalars().all()
    )
    if not vocabs:
        return []
    vocab_ids = [v.id for v in vocabs]
    rows = list(
        db.execute(
            select(VocabularyTerm)
            .where(
                VocabularyTerm.vocabulary_id.in_(vocab_ids),
                VocabularyTerm.is_active.is_(True),
            )
            .order_by(VocabularyTerm.term.asc())
        )
        .scalars()
        .all()
    )
    q_low = (q or "").strip().lower()
    matches: list[dict[str, str]] = []
    for t in rows:
        syns = t.synonyms or ""
        if not q_low or q_low in t.term.lower() or q_low in syns.lower():
            matches.append(
                {
                    "term": t.term,
                    "code": t.code or "",
                    "synonyms": syns,
                }
            )
            if len(matches) >= limit:
                break
    return matches


def validate_and_normalize_strict_vocabulary_value(
    db: Session,
    *,
    target_field: str,
    raw_value: str | None,
) -> str | None:
    """Validate and canonicalize a field value when linked to a strict-mode vocabulary."""
    if raw_value is None or not str(raw_value).strip():
        return raw_value
    if not is_module_enabled(db, "vocabularies"):
        return raw_value

    vocab = db.execute(
        select(Vocabulary).where(
            Vocabulary.target_field == target_field,
            Vocabulary.mode == "strict",
        )
    ).scalar_one_or_none()
    if vocab is None:
        return raw_value

    active_terms = list(
        db.execute(
            select(VocabularyTerm).where(
                VocabularyTerm.vocabulary_id == vocab.id,
                VocabularyTerm.is_active.is_(True),
            )
        )
        .scalars()
        .all()
    )
    if not active_terms:
        raise ValueError(
            f"Strict vocabulary '{vocab.name}' has no active approved terms yet."
        )

    canonical_by_lower: dict[str, str] = {
        t.term.strip().lower(): t.term for t in active_terms
    }
    syn_to_canonical: dict[str, str] = {}
    for t in active_terms:
        for syn in _split_csv_tokens(t.synonyms):
            syn_to_canonical.setdefault(syn.lower(), t.term)

    is_multi = (
        CONTROLLED_FIELD_MAP[target_field][1]
        if target_field in CONTROLLED_FIELD_MAP
        else False
    )
    if is_multi:
        resolved_tokens: list[str] = []
        for tok in _split_csv_tokens(str(raw_value)):
            low = tok.lower()
            canon = canonical_by_lower.get(low) or syn_to_canonical.get(low)
            if canon is None:
                raise ValueError(
                    f"'{tok}' is not an approved term in strict vocabulary '{vocab.name}'."
                )
            resolved_tokens.append(canon)
        return _join_csv_tokens(resolved_tokens)

    clean = str(raw_value).strip()
    low = clean.lower()
    canon = canonical_by_lower.get(low) or syn_to_canonical.get(low)
    if canon is None:
        raise ValueError(
            f"'{clean}' is not an approved term in strict vocabulary '{vocab.name}'."
        )
    return canon


def validate_strict_vocabularies_for_object(
    db: Session,
    *,
    core_data: dict[str, Any],
    custom_inputs: dict[int, str] | None = None,
    changed_core_fields: set[str] | None = None,
    changed_custom_ids: set[int] | None = None,
) -> tuple[dict[str, Any], dict[int, str] | None]:
    """Validate and normalize core and custom text fields against strict-mode vocabularies."""
    if not is_module_enabled(db, "vocabularies"):
        return core_data, custom_inputs

    out_core = dict(core_data)
    for field_key in CONTROLLED_FIELD_MAP:
        if changed_core_fields is not None and field_key not in changed_core_fields:
            continue
        if field_key in out_core and out_core[field_key] not in (None, ""):
            out_core[field_key] = validate_and_normalize_strict_vocabulary_value(
                db,
                target_field=field_key,
                raw_value=str(out_core[field_key]),
            )

    if custom_inputs is None:
        return out_core, None

    out_custom = dict(custom_inputs)
    for fid, raw_val in list(out_custom.items()):
        if changed_custom_ids is not None and fid not in changed_custom_ids:
            continue
        if raw_val not in (None, ""):
            normalized = validate_and_normalize_strict_vocabulary_value(
                db,
                target_field=f"{CUSTOM_FIELD_PREFIX}{fid}",
                raw_value=str(raw_val),
            )
            out_custom[fid] = normalized if normalized is not None else ""
    return out_core, out_custom
