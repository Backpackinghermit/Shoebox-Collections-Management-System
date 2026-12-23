"""Unified internal module interface and registry for optional collection modules.

To add, edit, or remove a module, update its dedicated file in ``app/modules/``
and register/unregister it in ``MODULE_REGISTRY`` below.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.modules.accessions import AccessionsModule
from app.modules.base import CollectionModule, ModuleDefinition, ModuleRegistry
from app.modules.condition_reports import ConditionReportsModule
from app.modules.exhibitions import ExhibitionsModule
from app.modules.loans import LoansModule
from app.modules.presets import ModulePreset, build_module_presets, detect_active_preset
from app.modules.vocabularies import VocabulariesModule

MODULE_REGISTRY = ModuleRegistry(
    [
        ExhibitionsModule(),
        LoansModule(),
        AccessionsModule(),
        ConditionReportsModule(),
        VocabulariesModule(),
    ]
)
OPTIONAL_MODULES: dict[str, ModuleDefinition] = MODULE_REGISTRY.definitions
MODULE_PRESETS: list[ModulePreset] = build_module_presets(OPTIONAL_MODULES)


def get_enabled_modules(db: Session) -> dict[str, bool]:
    """Return {module_key: bool} for all registered optional modules."""
    return MODULE_REGISTRY.enabled_map(db)


def is_module_enabled(db: Session, module_key: str) -> bool:
    """Check whether a specific optional module is currently enabled."""
    return MODULE_REGISTRY.enabled_map(db).get(module_key, False)


__all__ = [
    "AccessionsModule",
    "CollectionModule",
    "ConditionReportsModule",
    "ExhibitionsModule",
    "LoansModule",
    "MODULE_PRESETS",
    "MODULE_REGISTRY",
    "ModuleDefinition",
    "ModulePreset",
    "ModuleRegistry",
    "OPTIONAL_MODULES",
    "VocabulariesModule",
    "detect_active_preset",
    "get_enabled_modules",
    "is_module_enabled",
]
