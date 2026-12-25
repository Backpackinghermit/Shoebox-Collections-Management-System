"""Optional Controlled Vocabularies module."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, exists, func, or_, select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models import CollectionObject, CustomFieldValue, User, Vocabulary, VocabularyTerm
from app.modules.base import ModuleDefinition


class VocabulariesModule:
    """Optional Controlled Vocabularies module (default off)."""

    definition = ModuleDefinition(
        key="vocabularies",
        label="Controlled Vocabularies",
        tab_label="",
        tab_href="",
        object_subtab_key="",
        object_subtab_label="",
        list_type="vocabulary",
        description="Manage approved hierarchical term lists (e.g. Nomenclature, materials, keywords), synonyms, CSV term imports, and merge tools.",
        default_enabled=False,
    )

    def list_assignable_targets(self, db: Session) -> list[dict[str, Any]]:
        return []

    def add_objects(self, db: Session, *, target_id: int, object_ids: list[int], user: User) -> tuple[str, int]:
        return "/vocabularies", 0

    def get_object_memberships(self, db: Session, object_id: int) -> list[dict[str, Any]]:
        return []

    def build_search_clause(self, like_pattern: str) -> Any:
        # Match objects containing any active vocabulary term whose term or synonyms match
        # `like_pattern` across standard and custom text fields. (Full hierarchy + Boolean
        # expansion lives in app.services.search_service.build_object_search.)
        term_like = (
            "%"
            + func.replace(
                func.replace(
                    func.replace(func.lower(VocabularyTerm.term), "\\", "\\\\"),
                    "%",
                    "\\%",
                ),
                "_",
                "\\_",
            )
            + "%"
        )
        return exists(
            select(VocabularyTerm.id)
            .join(Vocabulary, Vocabulary.id == VocabularyTerm.vocabulary_id)
            .where(
                VocabularyTerm.is_active.is_(True),
                or_(
                    func.lower(VocabularyTerm.term).like(like_pattern, escape="\\"),
                    func.lower(VocabularyTerm.synonyms).like(like_pattern, escape="\\"),
                ),
                or_(
                    func.lower(CollectionObject.object_type).like(term_like, escape="\\"),
                    func.lower(CollectionObject.medium).like(term_like, escape="\\"),
                    func.lower(CollectionObject.keywords).like(term_like, escape="\\"),
                    func.lower(CollectionObject.maker).like(term_like, escape="\\"),
                    func.lower(CollectionObject.condition).like(term_like, escape="\\"),
                    func.lower(CollectionObject.credit_line).like(term_like, escape="\\"),
                    exists(
                        select(CustomFieldValue.id).where(
                            CustomFieldValue.object_id == CollectionObject.id,
                            func.lower(CustomFieldValue.value_text).like(term_like, escape="\\"),
                        )
                    ),
                ),
            )
        )

    def get_data_summary(self, db: Session) -> dict[str, Any]:
        vocab_count = int(db.execute(select(func.count(Vocabulary.id))).scalar_one())
        term_count = int(db.execute(select(func.count(VocabularyTerm.id))).scalar_one())
        v_word = "vocabulary" if vocab_count == 1 else "vocabularies"
        t_word = "term" if term_count == 1 else "terms"
        return {
            "records": term_count,
            "linked_objects": 0,
            "active_warnings": 0,
            "overdue_count": 0,
            "returned_count": 0,
            "status_line": f"{vocab_count} {v_word}, {term_count} {t_word}",
            "hide_message": f"{vocab_count} {v_word} and {term_count} approved {t_word} will be hidden, not deleted. Object text values stay intact.",
        }

    def erase_all_data(self, db: Session, config: AppConfig) -> dict[str, int]:
        summary = self.get_data_summary(db)
        db.execute(delete(VocabularyTerm))
        db.execute(delete(Vocabulary))
        db.flush()
        return {
            "deleted_records": int(summary["records"]),
            "unlinked_objects": 0,
        }
