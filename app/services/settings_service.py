"""Admin settings service: General/Network, Users & Roles, Custom Fields, Feature Toggles & Erase, Backup Schedule."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models import (
    CustomFieldDefinition,
    CustomFieldValue,
    FeatureFlag,
    User,
    UserSession,
    Vocabulary,
    utcnow,
)
from app.modules import MODULE_PRESETS, MODULE_REGISTRY
from app.security import hash_password
from app.services.audit_service import log_audit_event
from app.services.backup_service import create_backup_to_folder, prune_old_backups
from app.services.network_service import ensure_self_signed_cert, parse_allowed_hosts
from app.services.object_service import get_custom_field_choices, list_custom_field_definitions
from app.services.setup_service import get_setting, set_setting

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,80}$")


# ---------------------------------------------------------------------------
# 1. General & Network Settings
# ---------------------------------------------------------------------------


def update_general_and_network_settings(
    db: Session,
    config: AppConfig,
    *,
    institution_name: str,
    lan_enabled: bool,
    port: int,
    preferred_lan_ip: str,
    https_enabled: bool,
    allowed_hosts: str,
    actor: User,
) -> dict[str, bool]:
    """Save institution name and network/HTTPS settings; generate TLS cert on demand when HTTPS is enabled."""
    clean_inst = (institution_name or "").strip()[:200]
    if not clean_inst:
        raise ValueError("Institution name is required.")

    if not (1 <= int(port) <= 65535):
        raise ValueError("Port number must be between 1 and 65535.")

    bind_host = "0.0.0.0" if lan_enabled else "127.0.0.1"
    clean_pref_ip = (preferred_lan_ip or "").strip()[:64]
    normalized_hosts = ", ".join(parse_allowed_hosts(allowed_hosts))

    prev = {
        "institution_name": get_setting(db, "institution_name", ""),
        "lan_enabled": get_setting(db, "lan_enabled", "false"),
        "bind_host": get_setting(db, "bind_host", "127.0.0.1"),
        "port": get_setting(db, "port", str(config.default_port)),
        "preferred_lan_ip": get_setting(db, "preferred_lan_ip", ""),
        "https_enabled": get_setting(db, "https_enabled", "false"),
        "allowed_hosts": get_setting(db, "allowed_hosts", ""),
    }

    updates = {
        "institution_name": clean_inst,
        "lan_enabled": "true" if lan_enabled else "false",
        "bind_host": bind_host,
        "port": str(int(port)),
        "preferred_lan_ip": clean_pref_ip,
        "https_enabled": "true" if https_enabled else "false",
        "allowed_hosts": normalized_hosts,
    }

    if https_enabled:
        extra = [h for h in parse_allowed_hosts(normalized_hosts)]
        if clean_pref_ip:
            extra.append(clean_pref_ip)
        ensure_self_signed_cert(
            config,
            institution_name=clean_inst,
            extra_hosts=extra,
            force_regenerate=False,
        )

    diffs: dict[str, dict[str, Any]] = {}
    for k, new_val in updates.items():
        if prev[k] != new_val:
            diffs[k] = {"old": prev[k], "new": new_val}
        set_setting(db, k, new_val, user_id=actor.id)

    restart_needed = any(
        prev[k] != updates[k] for k in ("lan_enabled", "bind_host", "port", "https_enabled")
    )

    if diffs:
        log_audit_event(
            db,
            user=actor,
            entity_type="settings",
            entity_id="general_network",
            action="update",
            summary=f"Updated general/network settings ({', '.join(diffs.keys())})",
            changes=diffs,
        )
    db.commit()
    return {"restart_needed": restart_needed}


# ---------------------------------------------------------------------------
# 2. Backup Schedule & Retention Settings
# ---------------------------------------------------------------------------


def update_backup_schedule_settings(
    db: Session,
    config: AppConfig,
    *,
    backup_frequency: str,
    backup_dir: str,
    backup_retention_count: int,
    actor: User,
) -> Path:
    """Validate and save backup frequency, destination folder, and retention count."""
    freq = (backup_frequency or "daily").strip().lower()
    if freq not in {"manual", "daily", "weekly"}:
        raise ValueError("Backup frequency must be daily, weekly, or manual.")

    if not (1 <= int(backup_retention_count) <= 365):
        raise ValueError("Retention count must be between 1 and 365 backups.")

    raw_dir = (backup_dir or "").strip()
    resolved_dir = Path(raw_dir).expanduser().resolve() if raw_dir else config.backups_dir
    try:
        resolved_dir.mkdir(parents=True, exist_ok=True)
        probe = resolved_dir / ".collections_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        raise ValueError(f"Backup folder '{resolved_dir}' is not writable: {exc}") from exc

    prev = {
        "backup_frequency": get_setting(db, "backup_frequency", "daily"),
        "backup_dir": get_setting(db, "backup_dir", str(config.backups_dir)),
        "backup_retention_count": get_setting(db, "backup_retention_count", "14"),
    }
    updates = {
        "backup_frequency": freq,
        "backup_dir": str(resolved_dir),
        "backup_retention_count": str(int(backup_retention_count)),
    }
    diffs = {
        k: {"old": prev[k], "new": v}
        for k, v in updates.items()
        if prev[k] != v
    }
    for k, v in updates.items():
        set_setting(db, k, v, user_id=actor.id)

    prune_old_backups(resolved_dir, int(backup_retention_count))

    if diffs:
        log_audit_event(
            db,
            user=actor,
            entity_type="settings",
            entity_id="backup_schedule",
            action="update",
            summary=f"Updated backup settings (frequency={freq}, keep={int(backup_retention_count)})",
            changes=diffs,
        )
    db.commit()
    return resolved_dir


# ---------------------------------------------------------------------------
# 3. Users & Permissions
# ---------------------------------------------------------------------------


def list_users(db: Session) -> list[User]:
    """Return all user accounts ordered with active admins first, then username."""
    stmt = select(User).order_by(User.is_active.desc(), User.role.asc(), User.username.asc())
    return list(db.execute(stmt).scalars().all())


def _active_admin_count(db: Session, *, exclude_user_id: int | None = None) -> int:
    stmt = select(func.count(User.id)).where(User.role == "admin", User.is_active.is_(True))
    if exclude_user_id is not None:
        stmt = stmt.where(User.id != exclude_user_id)
    return int(db.execute(stmt).scalar_one())


def create_user_account(
    db: Session,
    *,
    username: str,
    display_name: str,
    email: str | None,
    role: str,
    password: str,
    actor: User,
) -> User:
    """Create a new user or administrator account."""
    clean_username = (username or "").strip()
    if not _USERNAME_RE.fullmatch(clean_username):
        raise ValueError(
            "Username must be 2–80 characters using letters, numbers, dots, hyphens, or underscores."
        )

    clean_display = (display_name or "").strip()[:120] or clean_username
    clean_email = (email or "").strip()[:255] or None
    clean_role = (role or "user").strip().lower()
    if clean_role not in {"user", "admin", "viewer"}:
        raise ValueError("Role must be 'user', 'viewer', or 'admin'.")
    if len(password or "") < 8:
        raise ValueError("Password must be at least 8 characters.")

    existing = db.execute(
        select(User).where(func.lower(User.username) == clean_username.lower())
    ).scalar_one_or_none()
    if existing is not None:
        raise ValueError(f"Username '{clean_username}' is already taken.")

    new_user = User(
        username=clean_username,
        display_name=clean_display,
        email=clean_email,
        password_hash=hash_password(password),
        role=clean_role,
        is_active=True,
    )
    db.add(new_user)
    db.flush()

    log_audit_event(
        db,
        user=actor,
        entity_type="user",
        entity_id=new_user.id,
        action="create",
        summary=f"Created {clean_role} account '{clean_username}' ({clean_display})",
    )
    db.commit()
    db.refresh(new_user)
    return new_user


def update_user_account(
    db: Session,
    *,
    target_user_id: int,
    display_name: str,
    email: str | None,
    role: str,
    is_active: bool,
    actor: User,
) -> User:
    """Update a user's display name, email, role, or active status with last-admin lockout guards."""
    target = db.get(User, target_user_id)
    if target is None:
        raise LookupError("User account not found.")

    clean_display = (display_name or "").strip()[:120]
    if not clean_display:
        raise ValueError("Display name is required.")
    clean_email = (email or "").strip()[:255] or None
    clean_role = (role or target.role).strip().lower()
    if clean_role not in {"user", "admin", "viewer"}:
        raise ValueError("Role must be 'user', 'viewer', or 'admin'.")

    if target.id == actor.id:
        if not is_active:
            raise ValueError("You cannot deactivate your own currently signed-in account.")
        if clean_role != "admin":
            raise ValueError("You cannot remove administrator access from your own signed-in account.")

    if target.role == "admin" and target.is_active and (clean_role != "admin" or not is_active):
        if _active_admin_count(db, exclude_user_id=target.id) == 0:
            raise ValueError("At least one active administrator account must remain.")

    changes: dict[str, dict[str, Any]] = {}
    if target.display_name != clean_display:
        changes["display_name"] = {"old": target.display_name, "new": clean_display}
        target.display_name = clean_display
    if target.email != clean_email:
        changes["email"] = {"old": target.email, "new": clean_email}
        target.email = clean_email
    if target.role != clean_role:
        changes["role"] = {"old": target.role, "new": clean_role}
        target.role = clean_role
    if target.is_active != bool(is_active):
        changes["is_active"] = {"old": target.is_active, "new": bool(is_active)}
        target.is_active = bool(is_active)
        if not target.is_active:
            db.execute(delete(UserSession).where(UserSession.user_id == target.id))

    target.updated_at = utcnow()
    if changes:
        log_audit_event(
            db,
            user=actor,
            entity_type="user",
            entity_id=target.id,
            action="update",
            summary=f"Updated user '{target.username}' ({', '.join(changes.keys())})",
            changes=changes,
        )
    db.commit()
    db.refresh(target)
    return target


def reset_user_password(
    db: Session,
    *,
    target_user_id: int,
    new_password: str,
    actor: User,
) -> User:
    """Reset a user's password (admin action) and revoke their existing sessions."""
    target = db.get(User, target_user_id)
    if target is None:
        raise LookupError("User account not found.")
    if len(new_password or "") < 8:
        raise ValueError("New password must be at least 8 characters.")

    target.password_hash = hash_password(new_password)
    target.updated_at = utcnow()
    db.execute(delete(UserSession).where(UserSession.user_id == target.id))

    log_audit_event(
        db,
        user=actor,
        entity_type="user",
        entity_id=target.id,
        action="reset_password",
        summary=f"Reset password for user '{target.username}'",
    )
    db.commit()
    db.refresh(target)
    return target


# ---------------------------------------------------------------------------
# 4. Custom Fields & Table Columns
# ---------------------------------------------------------------------------


def list_custom_fields_with_usage(db: Session) -> list[dict[str, Any]]:
    """Return all custom field definitions paired with decoded options and value usage counts."""
    defs = list_custom_field_definitions(db)
    counts = {
        fid: int(cnt)
        for fid, cnt in db.execute(
            select(CustomFieldValue.field_id, func.count(CustomFieldValue.id)).group_by(
                CustomFieldValue.field_id
            )
        ).all()
    }
    return [
        {
            "definition": d,
            "choices": get_custom_field_choices(d),
            "choices_csv": ", ".join(get_custom_field_choices(d)),
            "usage_count": counts.get(d.id, 0),
        }
        for d in defs
    ]


def update_custom_field_definition(
    db: Session,
    *,
    field_id: int,
    label: str,
    choices_raw: str | None,
    show_in_table: bool,
    actor: User,
) -> CustomFieldDefinition:
    """Update a custom field's display label, choice options, or All Objects table column visibility."""
    defn = db.get(CustomFieldDefinition, field_id)
    if defn is None:
        raise LookupError("Custom field not found.")

    clean_label = (label or "").strip()[:120]
    if not clean_label:
        raise ValueError("Field label is required.")

    choices_json = defn.choices_json
    if defn.field_type == "choice":
        parts = [p.strip() for p in re.split(r"[,\n]+", choices_raw or "") if p.strip()]
        if not parts:
            raise ValueError("Choice fields require at least one comma-separated option.")
        choices_json = json.dumps(parts)

    changes: dict[str, dict[str, Any]] = {}
    if defn.label != clean_label:
        changes["label"] = {"old": defn.label, "new": clean_label}
        defn.label = clean_label
    if defn.choices_json != choices_json:
        changes["choices"] = {"old": defn.choices_json, "new": choices_json}
        defn.choices_json = choices_json
    if defn.show_in_table != bool(show_in_table):
        changes["show_in_table"] = {"old": defn.show_in_table, "new": bool(show_in_table)}
        defn.show_in_table = bool(show_in_table)

    if changes:
        log_audit_event(
            db,
            user=actor,
            entity_type="custom_field",
            entity_id=defn.id,
            action="update",
            summary=f"Updated custom field '{defn.label}'",
            changes=changes,
        )
    db.commit()
    db.refresh(defn)
    return defn


def reorder_custom_field_definition(
    db: Session,
    *,
    field_id: int,
    direction: str,
    actor: User,
) -> None:
    """Move a custom field up or down in display order."""
    defs = list_custom_field_definitions(db)
    for idx, d in enumerate(defs):
        d.sort_order = idx

    target_idx = next((i for i, d in enumerate(defs) if d.id == field_id), None)
    if target_idx is None:
        raise LookupError("Custom field not found.")

    swap_idx = target_idx - 1 if direction == "up" else target_idx + 1
    if 0 <= swap_idx < len(defs):
        defs[target_idx].sort_order, defs[swap_idx].sort_order = (
            defs[swap_idx].sort_order,
            defs[target_idx].sort_order,
        )
        log_audit_event(
            db,
            user=actor,
            entity_type="custom_field",
            entity_id=field_id,
            action="reorder",
            summary=f"Reordered custom field '{defs[target_idx].label}' ({direction})",
        )
        db.commit()


def delete_custom_field_definition(
    db: Session,
    *,
    field_id: int,
    actor: User,
) -> None:
    """Delete a custom field definition and its stored EAV values."""
    defn = db.get(CustomFieldDefinition, field_id)
    if defn is None:
        raise LookupError("Custom field not found.")

    val_count = int(
        db.execute(
            select(func.count(CustomFieldValue.id)).where(CustomFieldValue.field_id == defn.id)
        ).scalar_one()
    )
    linked_vocabs = list(
        db.execute(
            select(Vocabulary).where(Vocabulary.target_field == f"custom:{defn.id}")
        )
        .scalars()
        .all()
    )
    for vocab in linked_vocabs:
        vocab.target_field = None
    label_snap = defn.label
    db.delete(defn)
    log_audit_event(
        db,
        user=actor,
        entity_type="custom_field",
        entity_id=field_id,
        action="delete",
        summary=f"Deleted custom field '{label_snap}' ({val_count} stored value(s) removed)",
    )
    db.commit()


# ---------------------------------------------------------------------------
# 5. Optional Feature Toggles & Advanced Module Erase
# ---------------------------------------------------------------------------


def list_feature_rows_for_settings(db: Session) -> list[dict[str, Any]]:
    """Return optional module definitions, enabled flags, and live data summaries for Settings -> Features."""
    enabled_map = MODULE_REGISTRY.enabled_map(db)
    rows: list[dict[str, Any]] = []
    for key, mod in MODULE_REGISTRY.modules.items():
        summary = mod.get_data_summary(db)
        rows.append(
            {
                "key": key,
                "definition": mod.definition,
                "enabled": enabled_map.get(key, False),
                "summary": summary,
                "erase_phrase": f"ERASE {key.upper()}",
            }
        )
    return rows


def toggle_feature_module(
    db: Session,
    *,
    module_key: str,
    enabled: bool,
    acknowledge_warnings: bool,
    actor: User,
) -> FeatureFlag:
    """Toggle an optional module's visibility without running migrations or altering stored data."""
    mod = MODULE_REGISTRY.get(module_key)
    if mod is None:
        raise LookupError(f"Unknown feature module '{module_key}'.")

    summary = mod.get_data_summary(db)
    if not enabled and summary.get("active_warnings", 0) > 0 and not acknowledge_warnings:
        warn_cnt = summary["active_warnings"]
        overdue_cnt = summary.get("overdue_count", 0)
        detail = f" (including {overdue_cnt} overdue)" if overdue_cnt else ""
        raise ValueError(
            f"You have {warn_cnt} active loan(s){detail}. Please check the acknowledgment box "
            f"to confirm turning off {mod.definition.label}."
        )

    now = utcnow()
    flag = db.get(FeatureFlag, module_key)
    prev_state = flag.enabled if flag is not None else mod.definition.default_enabled
    if flag is None:
        flag = FeatureFlag(
            module_key=module_key,
            enabled=bool(enabled),
            updated_at=now,
            updated_by=actor.id,
        )
        db.add(flag)
    else:
        flag.enabled = bool(enabled)
        flag.updated_at = now
        flag.updated_by = actor.id

    state_word = "enabled" if enabled else "disabled (hidden)"
    log_audit_event(
        db,
        user=actor,
        entity_type="feature_flag",
        entity_id=module_key,
        action="toggle",
        summary=f"Module '{mod.definition.label}' {state_word} by {actor.username}",
        changes={"enabled": {"old": prev_state, "new": bool(enabled)}},
    )
    db.commit()
    db.refresh(flag)
    return flag


def apply_feature_preset(
    db: Session,
    *,
    preset_key: str,
    acknowledge_warnings: bool = False,
    actor: User,
) -> str:
    """Apply a named starter preset by updating all optional module visibility flags."""
    preset = next((p for p in MODULE_PRESETS if p.key == preset_key), None)
    if preset is None:
        raise LookupError(f"Unknown feature preset '{preset_key}'.")

    target_on = set(preset.enabled_modules)
    enabled_map = MODULE_REGISTRY.enabled_map(db)
    if not acknowledge_warnings:
        for mod_key, mod in MODULE_REGISTRY.modules.items():
            if enabled_map.get(mod_key, False) and mod_key not in target_on:
                summary = mod.get_data_summary(db)
                if summary.get("active_warnings", 0) > 0:
                    warn_cnt = summary["active_warnings"]
                    overdue_cnt = summary.get("overdue_count", 0)
                    detail = f" (including {overdue_cnt} overdue)" if overdue_cnt else ""
                    raise ValueError(
                        f"Preset '{preset.label}' would hide {mod.definition.label}, "
                        f"which has {warn_cnt} active loan(s){detail}. "
                        "Confirm the warning to apply this preset anyway."
                    )

    now = utcnow()
    for mod_key in MODULE_REGISTRY.modules.keys():
        flag = db.get(FeatureFlag, mod_key)
        should_enable = mod_key in target_on
        if flag is None:
            db.add(
                FeatureFlag(
                    module_key=mod_key,
                    enabled=should_enable,
                    updated_at=now,
                    updated_by=actor.id,
                )
            )
        else:
            flag.enabled = should_enable
            flag.updated_at = now
            flag.updated_by = actor.id

    log_audit_event(
        db,
        user=actor,
        entity_type="feature_flag",
        entity_id=f"preset:{preset.key}",
        action="apply_preset",
        summary=f"Applied feature preset '{preset.label}' by {actor.username}",
    )
    db.commit()
    return preset.label


def erase_module_data_with_backup(
    db: Session,
    config: AppConfig,
    *,
    module_key: str,
    confirmation_text: str,
    actor: User,
) -> dict[str, Any]:
    """Create an automatic backup first, then permanently erase all records of a single optional module."""
    mod = MODULE_REGISTRY.get(module_key)
    if mod is None:
        raise LookupError(f"Unknown feature module '{module_key}'.")

    expected_phrase = f"ERASE {module_key.upper()}"
    if (confirmation_text or "").strip() != expected_phrase:
        raise ValueError(f"Please type '{expected_phrase}' exactly to confirm permanent deletion.")

    # Rule 3: Always make an automatic backup BEFORE erasing module data
    backup_res = create_backup_to_folder(
        db,
        config,
        user=actor,
        trigger=f"pre_erase_{module_key}",
        filename_prefix=f"collections_safety_pre_erase_{module_key}",
        apply_retention=False,
        update_auto_timestamp=False,
    )

    counts = mod.erase_all_data(db, config)
    log_audit_event(
        db,
        user=actor,
        entity_type="feature_flag",
        entity_id=module_key,
        action="erase_module_data",
        summary=(
            f"Erased all {mod.definition.label} data ({counts['deleted_records']} record(s)) "
            f"after automatic backup '{backup_res.filename}'"
        ),
    )
    db.commit()
    return {
        "backup_filename": backup_res.filename,
        "deleted_records": counts["deleted_records"],
        "unlinked_objects": counts["unlinked_objects"],
    }
