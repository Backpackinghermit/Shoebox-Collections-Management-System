"""Starter module presets for Setup and Settings -> Features."""

from __future__ import annotations

from dataclasses import dataclass

from app.modules.base import ModuleDefinition


@dataclass(frozen=True)
class ModulePreset:
    """Named starter combination of optional modules."""

    key: str
    label: str
    description: str
    enabled_modules: tuple[str, ...]
    badge: str = ""


def build_module_presets(optional_modules: dict[str, ModuleDefinition]) -> list[ModulePreset]:
    """Build ordered starter presets filtered to currently registered modules."""
    valid_keys = tuple(optional_modules.keys())
    valid_set = set(valid_keys)

    def _only_valid(keys: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(k for k in keys if k in valid_set)

    return [
        ModulePreset(
            key="simple",
            label="Simple catalog",
            description="Objects and Recent only — ideal for moving off a spreadsheet with zero extra clutter.",
            enabled_modules=(),
        ),
        ModulePreset(
            key="museum",
            label="Historical society / museum",
            description="Exhibitions, accession lots, condition history, and controlled vocabularies.",
            enabled_modules=_only_valid(("exhibitions", "accessions", "condition_reports", "vocabularies")),
            badge="Recommended",
        ),
        ModulePreset(
            key="archive",
            label="Archive / special collections",
            description="Accession lots and controlled vocabularies, without exhibitions or loans tabs.",
            enabled_modules=_only_valid(("accessions", "vocabularies")),
        ),
        ModulePreset(
            key="all",
            label="Full suite (enable all)",
            description="Turns on every optional module so all workflows are available right away.",
            enabled_modules=valid_keys,
        ),
    ]


def detect_active_preset(
    enabled_map: dict[str, bool],
    presets: list[ModulePreset],
) -> str | None:
    """Return the key of the preset matching `enabled_map`, or None for a custom mix."""
    current = {k for k, is_on in enabled_map.items() if is_on}
    for preset in presets:
        if current == set(preset.enabled_modules):
            return preset.key
    return None
