"""Core interfaces and registry for optional collection modules."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models import FeatureFlag, User


@dataclass(frozen=True)
class ModuleDefinition:
    """Metadata describing an optional module behind one internal interface."""

    key: str
    label: str
    tab_label: str
    tab_href: str
    object_subtab_key: str
    object_subtab_label: str
    list_type: str
    description: str
    default_enabled: bool = False


class CollectionModule(Protocol):
    """Internal interface implemented by every optional module (Exhibitions, Loans, future modules)."""

    definition: ModuleDefinition

    def list_assignable_targets(self, db: Session) -> list[dict[str, Any]]:
        """Return existing records [{id, label, count}] that objects can be added to."""
        ...

    def add_objects(self, db: Session, *, target_id: int, object_ids: list[int], user: User) -> tuple[str, int]:
        """Assign objects to a module record and return (redirect_url, added_count)."""
        ...

    def get_object_memberships(self, db: Session, object_id: int) -> list[dict[str, Any]]:
        """Return memberships for an object page's chips and module sub-tab."""
        ...

    def build_search_clause(self, like_pattern: str) -> Any:
        """Return a SQLAlchemy boolean expression matching objects in this module."""
        ...

    def get_data_summary(self, db: Session) -> dict[str, Any]:
        """Return counts and status line used when confirming module hide/erase in Settings -> Features."""
        ...

    def erase_all_data(self, db: Session, config: AppConfig) -> dict[str, int]:
        """Permanently delete all records owned by this module without touching objects."""
        ...


class ModuleRegistry:
    """Single internal registry governing all optional collection modules."""

    def __init__(self, modules: list[CollectionModule]) -> None:
        self._modules: dict[str, CollectionModule] = {m.definition.key: m for m in modules}

    @property
    def modules(self) -> dict[str, CollectionModule]:
        return self._modules

    @property
    def definitions(self) -> dict[str, ModuleDefinition]:
        return {k: m.definition for k, m in self._modules.items()}

    def get(self, key: str) -> CollectionModule | None:
        return self._modules.get(key)

    def enabled_map(self, db: Session) -> dict[str, bool]:
        rows = db.execute(select(FeatureFlag)).scalars().all()
        flags = {row.module_key: row.enabled for row in rows}
        return {
            key: flags.get(key, mod.definition.default_enabled)
            for key, mod in self._modules.items()
        }

    def enabled_modules(self, db: Session) -> list[CollectionModule]:
        emap = self.enabled_map(db)
        return [mod for key, mod in self._modules.items() if emap.get(key, False)]

    def list_enabled_targets(self, db: Session) -> dict[str, list[dict[str, Any]]]:
        """Return {module_key: [targets]} for every currently enabled module."""
        return {
            mod.definition.key: mod.list_assignable_targets(db)
            for mod in self.enabled_modules(db)
        }
