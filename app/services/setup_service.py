"""First-run setup, institution settings, and LAN network URL helpers."""

from __future__ import annotations

import socket
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models import AppSetting, AuditLog, FeatureFlag, User
from app.modules import OPTIONAL_MODULES
from app.security import hash_password


def is_setup_completed(db: Session) -> bool:
    """Return True once the first-run wizard has completed and an admin exists."""
    setting = db.get(AppSetting, "setup_completed")
    if setting is None or setting.value != "true":
        return False
    admin_count = db.execute(select(func.count(User.id)).where(User.role == "admin")).scalar_one()
    return admin_count > 0


def get_setting(db: Session, key: str, default: str = "") -> str:
    """Read a string setting from app_settings."""
    row = db.get(AppSetting, key)
    return row.value if row and row.value is not None else default


def set_setting(db: Session, key: str, value: str | None, user_id: int | None = None) -> None:
    """Upsert a setting in app_settings."""
    row = db.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key, value=value, updated_by=user_id)
        db.add(row)
    else:
        row.value = value
        row.updated_by = user_id


def detect_lan_ips() -> list[str]:
    """Detect non-loopback IPv4 addresses on this host."""
    ips: list[str] = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, family=socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            if not ip.startswith("127.") and ip not in ips:
                ips.insert(0, ip)
    except OSError:
        pass
    return ips


def complete_initial_setup(
    db: Session,
    config: AppConfig,
    *,
    institution_name: str,
    admin_username: str,
    admin_display_name: str,
    admin_password: str,
    enable_exhibitions: bool,
    enable_loans: bool,
    enable_accessions: bool = False,
    enable_condition_reports: bool = False,
    enable_vocabularies: bool = False,
    backup_frequency: str,
    backup_dir: str | None = None,
) -> User:
    """Create the initial admin account, feature flags, and baseline settings."""
    clean_username = admin_username.strip()
    if not clean_username:
        raise ValueError("Administrator username is required.")
    if db.execute(select(User.id).where(func.lower(User.username) == clean_username.lower())).scalar_one_or_none() is not None:
        raise ValueError("Administrator username already exists.")

    resolved_backup_dir = str(Path(backup_dir).expanduser().resolve()) if backup_dir else str(config.backups_dir)
    try:
        backup_path = Path(resolved_backup_dir)
        backup_path.mkdir(parents=True, exist_ok=True)
        probe = backup_path / ".collections_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError as exc:
        raise ValueError(f"Backup folder '{resolved_backup_dir}' is not writable: {exc}") from exc

    admin = User(
        username=clean_username,
        display_name=admin_display_name.strip() or clean_username,
        password_hash=hash_password(admin_password),
        role="admin",
        is_active=True,
    )
    db.add(admin)
    db.flush()

    defaults = {
        "institution_name": institution_name.strip() or "My Institution",
        "setup_completed": "true",
        "bind_host": config.default_host,
        "port": str(config.default_port),
        "lan_enabled": "false",
        "https_enabled": "false",
        "backup_frequency": backup_frequency if backup_frequency in {"manual", "daily", "weekly"} else "daily",
        "backup_dir": resolved_backup_dir,
        "backup_retention_count": "14",
    }
    for k, v in defaults.items():
        set_setting(db, k, v, user_id=admin.id)

    module_choices = {
        "exhibitions": enable_exhibitions,
        "loans": enable_loans,
        "accessions": enable_accessions,
        "condition_reports": enable_condition_reports,
        "vocabularies": enable_vocabularies,
    }
    for key, mod in OPTIONAL_MODULES.items():
        enabled = module_choices.get(key, mod.default_enabled)
        flag = db.get(FeatureFlag, key)
        if flag is None:
            db.add(FeatureFlag(module_key=key, enabled=enabled, updated_by=admin.id))
        else:
            flag.enabled = enabled
            flag.updated_by = admin.id

    db.add(
        AuditLog(
            user_id=admin.id,
            username_snapshot=admin.username,
            entity_type="settings",
            entity_id="initial_setup",
            action="create",
            summary=f"Completed initial setup for {defaults['institution_name']}",
        )
    )
    db.commit()
    db.refresh(admin)
    return admin
