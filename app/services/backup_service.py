"""Backup, scheduled backup, retention pruning, and guided restore service."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import AppConfig
from app.models import User, utcnow
from app.services.audit_service import log_audit_event
from app.services.setup_service import get_setting, is_setup_completed, set_setting

logger = logging.getLogger(__name__)

BACKUP_FORMAT_NAME = "collections-database-backup"
BACKUP_FORMAT_VERSION = 1
def _resolve_max_restore_bytes() -> int:
    """Resolve the restore uncompressed-size safety ceiling (default 256 GiB)."""
    raw = os.environ.get("COLLECTIONS_MAX_RESTORE_GIB", "").strip()
    if raw:
        try:
            gib = max(1, int(raw))
            return gib * 1024 * 1024 * 1024
        except ValueError:
            pass
    return 256 * 1024 * 1024 * 1024  # 256 GiB default zip-bomb ceiling


MAX_RESTORE_UNCOMPRESSED_BYTES = _resolve_max_restore_bytes()
RESTORE_DISK_MARGIN_BYTES = 64 * 1024 * 1024  # 64 MiB free-space safety buffer
_PRECOMPRESSED_EXTENSIONS = frozenset(
    {
        ".jpg",
        ".jpeg",
        ".png",
        ".webp",
        ".gif",
        ".heic",
        ".heif",
        ".pdf",
        ".zip",
        ".docx",
        ".xlsx",
        ".pptx",
        ".mp4",
        ".mov",
        ".m4v",
        ".avi",
        ".mp3",
        ".m4a",
        ".flac",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
    }
)
_COPY_CHUNK_BYTES = 1024 * 1024  # 1 MiB
REQUIRED_CORE_TABLES = {"app_settings", "users", "objects", "alembic_version"}

_BACKUP_LOCK = threading.Lock()


@dataclass(frozen=True)
class BackupResult:
    """Metadata describing a completed backup archive."""

    archive_path: Path | None
    filename: str
    size_bytes: int
    created_at_iso: str
    created_at_label: str
    manifest: dict[str, Any]


@dataclass(frozen=True)
class RestoreResult:
    """Metadata describing a completed backup restore."""

    safety_backup_filename: str | None
    restored_at_label: str
    manifest: dict[str, Any]


def format_backup_timestamp_label(dt: datetime) -> str:
    """Format a UTC datetime for human display in Settings and the global footer."""
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%d %H:%M UTC")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inspect_snapshot_db(snapshot_path: Path) -> tuple[str | None, dict[str, int]]:
    """Read Alembic revision and table counts directly from a snapshot SQLite file."""
    conn = sqlite3.connect(f"file:{snapshot_path}?mode=ro", uri=True)
    try:
        cur = conn.cursor()
        rev_row = cur.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
        alembic_rev = str(rev_row[0]) if rev_row else None

        counts: dict[str, int] = {}
        for tbl in ("objects", "clients", "condition_reports", "users"):
            exists = cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
            ).fetchone()
            if exists:
                cnt = cur.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                counts[tbl] = int(cnt)
            else:
                counts[tbl] = 0
        return alembic_rev, counts
    finally:
        conn.close()


def _create_sqlite_snapshot(source_db_path: Path, dest_db_path: Path) -> None:
    """Create a transactionally consistent single-file SQLite snapshot via the SQLite backup API."""
    if not source_db_path.is_file():
        raise FileNotFoundError(f"Database file not found at {source_db_path}")

    src_conn = sqlite3.connect(str(source_db_path), timeout=30.0)
    dst_conn = sqlite3.connect(str(dest_db_path))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def _collect_media_files(media_dir: Path) -> list[tuple[Path, str]]:
    """Return sorted [(absolute_path, archive_member_path)] for all regular files under media_dir.

    Skips regenerable cached web previews under `media/previews/` to keep backup archives lean.
    """
    items: list[tuple[Path, str]] = []
    if not media_dir.is_dir():
        return items
    for file_path in sorted(media_dir.rglob("*")):
        if file_path.is_file():
            rel_posix = file_path.relative_to(media_dir).as_posix()
            if rel_posix.startswith("previews/"):
                continue
            items.append((file_path, f"media/{rel_posix}"))
    return items


def ensure_staging_parent(config: AppConfig) -> Path:
    """Return a hidden staging directory on the same filesystem as data_dir (avoids small tmpfs /tmp)."""
    staging_root = config.data_dir / ".staging"
    staging_root.mkdir(parents=True, exist_ok=True)
    return staging_root


def _build_backup_zip_file(
    config: AppConfig,
    dest_zip_path: Path,
    *,
    institution_name: str,
    trigger: str,
    now: datetime,
) -> dict[str, Any]:
    """Build a complete backup ZIP archive (collections.db + media/ + manifest.json) at dest_zip_path."""
    staging_root = ensure_staging_parent(config)
    with tempfile.TemporaryDirectory(prefix="collections_bkp_", dir=staging_root) as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        snap_db = tmp_dir / "collections.db"
        _create_sqlite_snapshot(config.db_path, snap_db)

        db_sha256 = _sha256_file(snap_db)
        db_size = snap_db.stat().st_size
        alembic_rev, counts = _inspect_snapshot_db(snap_db)

        media_entries = _collect_media_files(config.media_dir)
        manifest_media: list[dict[str, Any]] = []
        for abs_path, arc_name in media_entries:
            manifest_media.append(
                {
                    "path": arc_name,
                    "size": abs_path.stat().st_size,
                    "sha256": _sha256_file(abs_path),
                }
            )

        manifest: dict[str, Any] = {
            "format": BACKUP_FORMAT_NAME,
            "format_version": BACKUP_FORMAT_VERSION,
            "created_at": now.astimezone(timezone.utc).isoformat(),
            "trigger": trigger,
            "institution_name": institution_name,
            "alembic_revision": alembic_rev,
            "includes_hidden_modules": True,
            "counts": counts,
            "database": {
                "filename": "collections.db",
                "size": db_size,
                "sha256": db_sha256,
            },
            "media_files": manifest_media,
        }

        dest_zip_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_zip = dest_zip_path.with_suffix(".zip.tmp")
        try:
            with zipfile.ZipFile(
                tmp_zip, mode="w", compression=zipfile.ZIP_DEFLATED, allowZip64=True
            ) as zf:
                zf.writestr("manifest.json", json.dumps(manifest, indent=2))
                zf.write(snap_db, arcname="collections.db")
                for abs_path, arc_name in media_entries:
                    compress = (
                        zipfile.ZIP_STORED
                        if abs_path.suffix.lower() in _PRECOMPRESSED_EXTENSIONS
                        else zipfile.ZIP_DEFLATED
                    )
                    zf.write(abs_path, arcname=arc_name, compress_type=compress)
            tmp_zip.replace(dest_zip_path)
        finally:
            if tmp_zip.exists():
                try:
                    tmp_zip.unlink()
                except OSError:
                    pass

    return manifest


def record_scheduled_backup_error(
    session_factory: sessionmaker[Session],
    error: Exception,
    *,
    now: datetime | None = None,
) -> None:
    """Persist the most recent scheduled backup failure so admins see a warning banner."""
    msg = f"{type(error).__name__}: {error}"[:500]
    ts_label = format_backup_timestamp_label(now or utcnow())
    with session_factory() as db:
        set_setting(db, "last_backup_error", msg)
        set_setting(db, "last_backup_error_at", ts_label)
        db.commit()


def clear_backup_error(db: Session) -> None:
    """Clear any stored scheduled backup warning banner state."""
    set_setting(db, "last_backup_error", "")
    set_setting(db, "last_backup_error_at", "")


def get_backup_error_state(db: Session) -> dict[str, str] | None:
    """Return {'message': ..., 'at': ...} if the last scheduled backup failed, else None."""
    msg = get_setting(db, "last_backup_error", "").strip()
    if not msg:
        return None
    at = get_setting(db, "last_backup_error_at", "").strip()
    return {"message": msg, "at": at}


def _record_backup_metadata(
    db: Session,
    *,
    now: datetime,
    filename: str,
    trigger: str,
    user: User | None,
    update_auto_timestamp: bool = False,
) -> str:
    """Update last_backup_at settings and append an audit log entry."""
    label = format_backup_timestamp_label(now)
    iso_str = now.astimezone(timezone.utc).isoformat()
    uid = user.id if user else None

    set_setting(db, "last_backup_at", label, user_id=uid)
    set_setting(db, "last_backup_iso", iso_str, user_id=uid)
    if update_auto_timestamp:
        set_setting(db, "last_auto_backup_iso", iso_str, user_id=uid)
    clear_backup_error(db)

    log_audit_event(
        db,
        user=user,
        entity_type="backup",
        entity_id=filename,
        action="backup",
        summary=f"Created backup archive '{filename}' ({trigger})",
    )
    db.commit()
    return label


def resolve_configured_backup_dir(db: Session, config: AppConfig) -> Path:
    """Resolve the institution's configured automatic backup folder, falling back to config.backups_dir."""
    raw = get_setting(db, "backup_dir", "").strip()
    if raw:
        candidate = Path(raw).expanduser().resolve()
    else:
        candidate = config.backups_dir
    try:
        candidate.mkdir(parents=True, exist_ok=True)
    except OSError:
        # External drive may be unplugged; still return the configured path so Settings -> Backup loads cleanly
        pass
    return candidate


def _unique_archive_path(folder: Path, prefix: str, now: datetime) -> Path:
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%d_%H%M%S")
    base_name = f"{prefix}_{stamp}.zip"
    candidate = folder / base_name
    counter = 2
    while candidate.exists():
        candidate = folder / f"{prefix}_{stamp}_{counter}.zip"
        counter += 1
    return candidate


def prune_old_backups(backup_dir: Path, retention_count: int) -> list[Path]:
    """Keep the newest `retention_count` standard backup archives in `backup_dir`, pruning older ones."""
    keep = max(1, int(retention_count))
    if not backup_dir.is_dir():
        return []
    archives = sorted(
        (
            p
            for p in backup_dir.glob("collections_backup_*.zip")
            if p.is_file()
        ),
        key=lambda p: (p.stat().st_mtime, p.name),
        reverse=True,
    )
    removed: list[Path] = []
    for stale in archives[keep:]:
        try:
            stale.unlink()
            removed.append(stale)
        except OSError:
            continue
    return removed


def create_backup_file_for_download(
    db: Session,
    config: AppConfig,
    *,
    user: User | None,
    now: datetime | None = None,
) -> tuple[Path, Path, BackupResult]:
    """Build a consistent downloadable backup ZIP archive on disk for streaming delivery.

    Returns (temp_dir, archive_path, result). Caller must remove temp_dir after sending the response.
    """
    ts = now or utcnow()
    institution_name = get_setting(db, "institution_name", "Collections")
    stamp = ts.astimezone(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"collections_backup_{stamp}.zip"

    staging_root = ensure_staging_parent(config)
    tmp_dir = Path(tempfile.mkdtemp(prefix="collections_dl_", dir=staging_root))
    out_zip = tmp_dir / filename
    try:
        with _BACKUP_LOCK:
            manifest = _build_backup_zip_file(
                config,
                out_zip,
                institution_name=institution_name,
                trigger="manual_download",
                now=ts,
            )
            size_bytes = out_zip.stat().st_size
            label = _record_backup_metadata(
                db,
                now=ts,
                filename=filename,
                trigger="manual download",
                user=user,
                update_auto_timestamp=False,
            )
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    result = BackupResult(
        archive_path=out_zip,
        filename=filename,
        size_bytes=size_bytes,
        created_at_iso=ts.astimezone(timezone.utc).isoformat(),
        created_at_label=label,
        manifest=manifest,
    )
    return tmp_dir, out_zip, result


def create_downloadable_backup(
    db: Session,
    config: AppConfig,
    *,
    user: User | None,
    now: datetime | None = None,
) -> tuple[bytes, BackupResult]:
    """Build a consistent one-button downloadable backup ZIP archive and return bytes."""
    tmp_dir, out_zip, res = create_backup_file_for_download(db, config, user=user, now=now)
    try:
        payload = out_zip.read_bytes()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    result = BackupResult(
        archive_path=None,
        filename=res.filename,
        size_bytes=len(payload),
        created_at_iso=res.created_at_iso,
        created_at_label=res.created_at_label,
        manifest=res.manifest,
    )
    return payload, result


def create_backup_to_folder(
    db: Session,
    config: AppConfig,
    *,
    user: User | None,
    trigger: str = "manual_folder",
    filename_prefix: str = "collections_backup",
    target_dir: Path | None = None,
    apply_retention: bool = True,
    update_auto_timestamp: bool = False,
    now: datetime | None = None,
) -> BackupResult:
    """Write a backup archive into the configured backup directory and optionally prune older archives."""
    ts = now or utcnow()
    institution_name = get_setting(db, "institution_name", "Collections")
    dest_dir = target_dir if target_dir is not None else resolve_configured_backup_dir(db, config)
    dest_dir.mkdir(parents=True, exist_ok=True)

    try:
        retention = max(1, int(get_setting(db, "backup_retention_count", "14") or "14"))
    except ValueError:
        retention = 14

    with _BACKUP_LOCK:
        out_zip = _unique_archive_path(dest_dir, filename_prefix, ts)
        manifest = _build_backup_zip_file(
            config,
            out_zip,
            institution_name=institution_name,
            trigger=trigger,
            now=ts,
        )
        size_bytes = out_zip.stat().st_size
        if apply_retention and filename_prefix == "collections_backup":
            prune_old_backups(dest_dir, retention)

        label = _record_backup_metadata(
            db,
            now=ts,
            filename=out_zip.name,
            trigger=trigger.replace("_", " "),
            user=user,
            update_auto_timestamp=update_auto_timestamp,
        )

    return BackupResult(
        archive_path=out_zip,
        filename=out_zip.name,
        size_bytes=size_bytes,
        created_at_iso=ts.astimezone(timezone.utc).isoformat(),
        created_at_label=label,
        manifest=manifest,
    )


def list_folder_backups(backup_dir: Path) -> list[dict[str, Any]]:
    """Return metadata for backup `.zip` files stored in `backup_dir`, newest first."""
    if not backup_dir.is_dir():
        return []
    files = sorted(
        (p for p in backup_dir.glob("collections_*.zip") if p.is_file()),
        key=lambda p: (p.stat().st_mtime, p.name),
        reverse=True,
    )
    items: list[dict[str, Any]] = []
    for p in files:
        stat = p.stat()
        mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
        items.append(
            {
                "filename": p.name,
                "size_bytes": stat.st_size,
                "modified_at": mtime,
                "modified_label": format_backup_timestamp_label(mtime),
                "is_safety": p.name.startswith("collections_safety_"),
            }
        )
    return items


def is_scheduled_backup_due(db: Session, *, now: datetime | None = None) -> bool:
    """Return True if an automatic daily or weekly backup is currently due."""
    if not is_setup_completed(db):
        return False

    freq = get_setting(db, "backup_frequency", "manual").strip().lower()
    if freq == "daily":
        interval = timedelta(hours=24)
    elif freq == "weekly":
        interval = timedelta(days=7)
    else:
        return False

    last_iso = (
        get_setting(db, "last_auto_backup_iso", "").strip()
        or get_setting(db, "last_backup_iso", "").strip()
    )
    if not last_iso:
        return True

    try:
        last_dt = datetime.fromisoformat(last_iso)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return True

    current = (now or utcnow()).astimezone(timezone.utc)
    return (current - last_dt) >= interval


def run_scheduled_backup_if_due(
    session_factory: sessionmaker[Session],
    config: AppConfig,
    *,
    now: datetime | None = None,
) -> BackupResult | None:
    """Check if a scheduled backup is due and execute it with retention pruning if needed."""
    with session_factory() as db:
        if not is_scheduled_backup_due(db, now=now):
            return None
        return create_backup_to_folder(
            db,
            config,
            user=None,
            trigger="scheduled",
            filename_prefix="collections_backup",
            apply_retention=True,
            update_auto_timestamp=True,
            now=now,
        )


class BackupScheduler:
    """Lightweight background thread that periodically runs due scheduled backups."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        config: AppConfig,
        *,
        check_interval_seconds: float = 60.0,
    ) -> None:
        self._session_factory = session_factory
        self._config = config
        self._interval = check_interval_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="collections-backup-scheduler",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _loop(self) -> None:
        # Wait briefly after boot before first check, then repeat every _interval
        if self._stop_event.wait(2.0):
            return
        while not self._stop_event.is_set():
            try:
                run_scheduled_backup_if_due(self._session_factory, self._config)
            except Exception as exc:
                logger.exception("Scheduled backup failed")
                try:
                    record_scheduled_backup_error(self._session_factory, exc)
                except Exception:
                    logger.exception("Failed to persist scheduled backup error")
            if self._stop_event.wait(self._interval):
                break


def _validate_and_stage_backup_zip(
    raw_bytes: bytes | None,
    staging_dir: Path,
    *,
    archive_path: Path | None = None,
) -> dict[str, Any]:
    """Extract and strictly verify a backup ZIP archive inside `staging_dir`.

    Raises ValueError on any corruption, missing file, checksum mismatch, insufficient disk space, or unsafe path.
    """
    if archive_path is not None:
        if not archive_path.is_file() or archive_path.stat().st_size == 0:
            raise ValueError("Uploaded backup file is empty.")
        zip_source: Path | io.BytesIO = archive_path
    else:
        if not raw_bytes:
            raise ValueError("Uploaded backup file is empty.")
        zip_source = io.BytesIO(raw_bytes)

    try:
        zf = zipfile.ZipFile(zip_source, mode="r")
    except zipfile.BadZipFile as exc:
        raise ValueError("The uploaded file is not a valid ZIP archive.") from exc

    with zf:
        infos = zf.infolist()
        total_uncompressed = 0
        names: set[str] = set()

        for info in infos:
            member_name = info.filename
            if not member_name or member_name.endswith("/"):
                continue
            if "\\" in member_name or member_name.startswith("/"):
                raise ValueError(f"Unsafe archive path '{member_name}' rejected.")
            posix_parts = PurePosixPath(member_name).parts
            if not posix_parts or any(part in ("..", ".", "") or ":" in part for part in posix_parts):
                raise ValueError(f"Unsafe archive path '{member_name}' rejected.")
            if member_name not in ("manifest.json", "collections.db") and posix_parts[0] != "media":
                raise ValueError(f"Unexpected file '{member_name}' in backup archive.")

            total_uncompressed += info.file_size
            if total_uncompressed > MAX_RESTORE_UNCOMPRESSED_BYTES:
                limit_gib = MAX_RESTORE_UNCOMPRESSED_BYTES / (1024**3)
                raise ValueError(
                    f"Backup archive exceeds the configured {limit_gib:.0f} GiB safety limit "
                    "(set COLLECTIONS_MAX_RESTORE_GIB to raise it)."
                )
            names.add(member_name)

        if "manifest.json" not in names or "collections.db" not in names:
            raise ValueError("Invalid backup archive: missing manifest.json or collections.db.")

        free_bytes = shutil.disk_usage(staging_dir).free
        if total_uncompressed + RESTORE_DISK_MARGIN_BYTES > free_bytes:
            need_gb = (total_uncompressed + RESTORE_DISK_MARGIN_BYTES) / (1024**3)
            avail_gb = free_bytes / (1024**3)
            raise ValueError(
                f"Not enough free disk space to stage this backup "
                f"(needs ~{need_gb:.2f} GiB, {avail_gb:.2f} GiB available)."
            )

        try:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("Backup manifest.json is malformed.") from exc

        if (
            not isinstance(manifest, dict)
            or manifest.get("format") != BACKUP_FORMAT_NAME
            or int(manifest.get("format_version") or 0) != BACKUP_FORMAT_VERSION
        ):
            raise ValueError("Unsupported backup manifest format or version.")

        # Extract database and media files safely into staging_dir (counting actual written bytes)
        staged_media = staging_dir / "media"
        for subdir in ("images", "thumbs", "previews", "docs"):
            (staged_media / subdir).mkdir(parents=True, exist_ok=True)

        extracted_total = 0
        for info in infos:
            if not info.filename or info.filename.endswith("/"):
                continue
            target = (staging_dir / info.filename).resolve()
            if not str(target).startswith(str(staging_dir.resolve())):
                raise ValueError(f"Path traversal detected for '{info.filename}'.")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src_fh, target.open("wb") as dst_fh:
                while True:
                    chunk = src_fh.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    extracted_total += len(chunk)
                    if extracted_total > MAX_RESTORE_UNCOMPRESSED_BYTES:
                        limit_gib = MAX_RESTORE_UNCOMPRESSED_BYTES / (1024**3)
                        raise ValueError(
                            f"Backup archive exceeds the configured {limit_gib:.0f} GiB safety limit "
                            "(set COLLECTIONS_MAX_RESTORE_GIB to raise it)."
                        )
                    dst_fh.write(chunk)

    staged_db = staging_dir / "collections.db"
    expected_db_info = manifest.get("database") or {}
    expected_db_sha = expected_db_info.get("sha256")
    if not expected_db_sha or _sha256_file(staged_db) != expected_db_sha:
        raise ValueError("Database checksum mismatch — backup archive appears corrupted.")

    # Verify SQLite integrity and required core tables
    try:
        conn = sqlite3.connect(f"file:{staged_db}?mode=ro", uri=True)
        try:
            integ_row = conn.execute("PRAGMA integrity_check;").fetchone()
            if not integ_row or str(integ_row[0]).lower() != "ok":
                raise ValueError("SQLite integrity check failed on backup database.")
            present_tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        raise ValueError(f"Backup database is not a valid SQLite file: {exc}") from exc

    missing_tables = REQUIRED_CORE_TABLES - present_tables
    if missing_tables:
        raise ValueError(
            f"Backup database is missing required tables: {', '.join(sorted(missing_tables))}."
        )

    # Verify every media file recorded in manifest.json
    for m_entry in manifest.get("media_files") or []:
        rel_path = str(m_entry.get("path") or "")
        expected_sha = str(m_entry.get("sha256") or "")
        if not rel_path.startswith("media/"):
            raise ValueError(f"Invalid media entry '{rel_path}' in manifest.")
        staged_file = (staging_dir / rel_path).resolve()
        if not staged_file.is_file():
            raise ValueError(f"Backup archive is missing media file '{rel_path}'.")
        if expected_sha and _sha256_file(staged_file) != expected_sha:
            raise ValueError(f"Checksum mismatch for media file '{rel_path}'.")

    return manifest


def restore_from_backup_archive(
    *,
    raw_bytes: bytes | None = None,
    archive_path: Path | None = None,
    archive_filename: str,
    config: AppConfig,
    engine: Engine,
    session_factory: sessionmaker[Session],
    run_migrations_fn: Callable[[AppConfig], None],
    actor_username: str,
) -> RestoreResult:
    """Validate a backup ZIP, create a pre-restore safety backup, and restore DB + media atomically."""
    ts = utcnow()
    staging_root = ensure_staging_parent(config)

    with tempfile.TemporaryDirectory(prefix="collections_restore_", dir=staging_root) as tmp_dir_str:
        staging_dir = Path(tmp_dir_str)
        manifest = _validate_and_stage_backup_zip(raw_bytes, staging_dir, archive_path=archive_path)

        # 1. Create pre-restore safety backup before modifying live data
        safety_filename: str | None = None
        if config.db_path.is_file():
            with session_factory() as pre_db:
                if is_setup_completed(pre_db):
                    safety_res = create_backup_to_folder(
                        pre_db,
                        config,
                        user=None,
                        trigger="pre_restore_safety",
                        filename_prefix="collections_safety_pre_restore",
                        target_dir=config.backups_dir,
                        apply_retention=False,
                        update_auto_timestamp=False,
                        now=ts,
                    )
                    safety_filename = safety_res.filename

        with _BACKUP_LOCK:
            # 2. Close all pooled SQLAlchemy connections before overwriting SQLite pages
            engine.dispose()

            # 3. Prepare media & DB rollback snapshots inside staging_dir before modifying live data
            rollback_media = staging_dir / "rollback_media"
            rollback_media.mkdir(parents=True, exist_ok=True)
            rollback_db = staging_dir / "rollback_collections.db"
            had_live_db = config.db_path.is_file()
            if had_live_db:
                live_src = sqlite3.connect(str(config.db_path), timeout=30.0)
                rb_dst = sqlite3.connect(str(rollback_db))
                try:
                    live_src.backup(rb_dst)
                finally:
                    rb_dst.close()
                    live_src.close()

            staged_media = staging_dir / "media"
            config.media_dir.mkdir(parents=True, exist_ok=True)

            for child in list(config.media_dir.iterdir()):
                shutil.move(str(child), str(rollback_media / child.name))

            try:
                for child in list(staged_media.iterdir()):
                    shutil.move(str(child), str(config.media_dir / child.name))
                for required_sub in (config.images_dir, config.thumbs_dir, config.previews_dir, config.docs_dir):
                    required_sub.mkdir(parents=True, exist_ok=True)

                # 4. Copy validated snapshot pages into live SQLite database using online backup API
                src_conn = sqlite3.connect(str(staging_dir / "collections.db"))
                dst_conn = sqlite3.connect(str(config.db_path), timeout=30.0)
                try:
                    src_conn.backup(dst_conn)
                    dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                finally:
                    dst_conn.close()
                    src_conn.close()

                engine.dispose()
                run_migrations_fn(config)
                engine.dispose()
            except Exception:
                # Roll back both media directory and live SQLite DB if restore or migration failed
                engine.dispose()
                if rollback_db.is_file():
                    try:
                        rb_src = sqlite3.connect(str(rollback_db))
                        rb_live = sqlite3.connect(str(config.db_path), timeout=30.0)
                        try:
                            rb_src.backup(rb_live)
                            rb_live.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                        finally:
                            rb_live.close()
                            rb_src.close()
                    except sqlite3.Error:
                        logger.exception("Failed to roll back SQLite database after restore failure")
                engine.dispose()
                for child in list(config.media_dir.iterdir()):
                    shutil.rmtree(child, ignore_errors=True) if child.is_dir() else child.unlink(missing_ok=True)
                for child in list(rollback_media.iterdir()):
                    shutil.move(str(child), str(config.media_dir / child.name))
                raise

        # 5. Record restore event in the restored database's audit log
        restored_label = format_backup_timestamp_label(ts)
        with session_factory() as post_db:
            actor = post_db.execute(
                select(User).where(User.username == actor_username, User.is_active.is_(True))
            ).scalar_one_or_none()
            obj_cnt = (manifest.get("counts") or {}).get("objects", 0)
            media_cnt = len(manifest.get("media_files") or [])
            log_audit_event(
                post_db,
                user=actor,
                entity_type="backup",
                entity_id=archive_filename[:80],
                action="restore",
                summary=(
                    f"Restored backup '{archive_filename}' by {actor_username} "
                    f"({obj_cnt} object(s), {media_cnt} media file(s))"
                ),
            )
            post_db.commit()

    return RestoreResult(
        safety_backup_filename=safety_filename,
        restored_at_label=restored_label,
        manifest=manifest,
    )


def browse_host_directories(config: AppConfig, path_raw: str | None = None) -> dict[str, Any]:
    """List subdirectories and mounted external drives on the host computer for the backup folder picker."""
    import os
    import sys

    quick_roots: list[dict[str, str]] = [
        {"label": "Default Backups Folder", "path": str(config.backups_dir)},
        {"label": "Home Folder", "path": str(Path.home())},
    ]

    if sys.platform == "win32":
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            drive = Path(f"{letter}:\\")
            if drive.exists():
                quick_roots.append({"label": f"Drive {letter}:", "path": str(drive)})
    elif sys.platform == "darwin":
        vols = Path("/Volumes")
        if vols.is_dir():
            for v in sorted(vols.iterdir()):
                if v.is_dir():
                    quick_roots.append({"label": f"Drive: {v.name}", "path": str(v)})
    else:
        user = os.environ.get("USER") or ""
        mount_bases = [Path("/mnt")]
        if user:
            mount_bases.extend([Path("/media") / user, Path("/run/media") / user])
        mount_bases.append(Path("/media"))
        seen_mounts: set[str] = {r["path"] for r in quick_roots}
        for base in mount_bases:
            if not base.is_dir():
                continue
            try:
                for child in sorted(base.iterdir()):
                    if child.is_dir():
                        resolved = str(child.resolve())
                        if resolved not in seen_mounts:
                            seen_mounts.add(resolved)
                            quick_roots.append({"label": f"Drive: {child.name}", "path": resolved})
            except OSError:
                continue

    if path_raw and path_raw.strip():
        candidate = Path(path_raw.strip()).expanduser()
        if candidate.is_dir():
            current = candidate.resolve()
        else:
            current = config.backups_dir
    else:
        current = config.backups_dir

    parent_path = str(current.parent) if current.parent != current else None
    directories: list[dict[str, str]] = []
    try:
        for entry in sorted(current.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_dir():
                    directories.append({"name": entry.name, "path": str(entry.resolve())})
            except OSError:
                continue
    except OSError:
        pass

    return {
        "current_path": str(current),
        "parent_path": parent_path,
        "quick_roots": quick_roots,
        "directories": directories,
    }


def pick_native_directory(
    initial_dir: str | None = None,
    title: str = "Choose backup folder",
) -> dict[str, Any]:
    """Open the host OS's native folder-picker dialog and return the chosen absolute path.

    Returns ``{"supported": bool, "cancelled": bool, "path": str | None}``.
    Falls back cleanly with ``supported=False`` on headless servers or when no GUI tool is available.
    """
    import os
    import subprocess
    import sys

    start_dir = ""
    if initial_dir and initial_dir.strip():
        candidate = Path(initial_dir.strip()).expanduser()
        if candidate.is_dir():
            start_dir = str(candidate.resolve())

    try:
        if sys.platform == "win32":
            # Use PowerShell + WinForms FolderBrowserDialog so it works reliably
            # both from source AND inside a PyInstaller-frozen Shoebox.exe bundle.
            ps_exe = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
            if ps_exe:
                ps_script = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "$owner = New-Object System.Windows.Forms.Form -Property @{ TopMost = $true }; "
                    "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
                    "$dlg.Description = $env:SHOEBOX_PICK_TITLE; "
                    "$dlg.ShowNewFolderButton = $true; "
                    "if ($env:SHOEBOX_PICK_DIR -and (Test-Path -LiteralPath $env:SHOEBOX_PICK_DIR)) { "
                    "  $dlg.SelectedPath = $env:SHOEBOX_PICK_DIR "
                    "}; "
                    "$res = $dlg.ShowDialog($owner); "
                    "$owner.Dispose(); "
                    "if ($res -eq [System.Windows.Forms.DialogResult]::OK -and $dlg.SelectedPath) { "
                    "  [Console]::Out.WriteLine($dlg.SelectedPath) "
                    "}"
                )
                child_env = os.environ.copy()
                child_env["SHOEBOX_PICK_TITLE"] = title
                child_env["SHOEBOX_PICK_DIR"] = start_dir
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                proc = subprocess.run(
                    [ps_exe, "-NoProfile", "-STA", "-Command", ps_script],
                    capture_output=True,
                    text=True,
                    env=child_env,
                    creationflags=creationflags,
                    timeout=300,
                )
                if proc.returncode == 0:
                    chosen = proc.stdout.strip()
                    if chosen:
                        return {"supported": True, "cancelled": False, "path": chosen}
                    return {"supported": True, "cancelled": True, "path": None}

        if sys.platform == "darwin":
            safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
            if start_dir:
                safe_start = start_dir.replace("\\", "\\\\").replace('"', '\\"')
                script = (
                    f'POSIX path of (choose folder with prompt "{safe_title}" '
                    f'default location POSIX file "{safe_start}")'
                )
            else:
                script = f'POSIX path of (choose folder with prompt "{safe_title}")'
            proc = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return {"supported": True, "cancelled": False, "path": proc.stdout.strip().rstrip("/") or "/"}
            return {"supported": True, "cancelled": True, "path": None}

        if sys.platform.startswith("linux"):
            if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                return {"supported": False, "cancelled": False, "path": None}

            zenity = shutil.which("zenity")
            if zenity:
                cmd = [zenity, "--file-selection", "--directory", "--modal", f"--title={title}"]
                if start_dir:
                    cmd.append(f"--filename={start_dir.rstrip('/')}/")
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
                if proc.returncode == 0 and proc.stdout.strip():
                    return {"supported": True, "cancelled": False, "path": proc.stdout.strip()}
                if proc.returncode in (1, 5):
                    return {"supported": True, "cancelled": True, "path": None}

            kdialog = shutil.which("kdialog")
            if kdialog:
                cmd = [kdialog, "--getexistingdirectory", start_dir or str(Path.home()), "--title", title]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
                if proc.returncode == 0 and proc.stdout.strip():
                    return {"supported": True, "cancelled": False, "path": proc.stdout.strip()}
                if proc.returncode == 1:
                    return {"supported": True, "cancelled": True, "path": None}

        # Non-frozen fallback (e.g. source install without zenity/kdialog): isolated tkinter subprocess.
        # Never invoke sys.executable when PyInstaller-frozen, or it relaunches Shoebox.exe.
        py_exe = None if getattr(sys, "frozen", False) else sys.executable
        if py_exe is None and sys.platform.startswith("linux"):
            py_exe = shutil.which("python3")
        if py_exe:
            tk_code = (
                "import sys, tkinter as tk\n"
                "from tkinter import filedialog\n"
                "root = tk.Tk()\n"
                "root.withdraw()\n"
                "root.attributes('-topmost', True)\n"
                "chosen = filedialog.askdirectory(title=sys.argv[1], initialdir=sys.argv[2] or None)\n"
                "root.destroy()\n"
                "if chosen:\n"
                "    print(chosen)\n"
            )
            proc = subprocess.run(
                [py_exe, "-c", tk_code, title, start_dir],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if proc.returncode == 0:
                chosen = proc.stdout.strip()
                if chosen:
                    return {"supported": True, "cancelled": False, "path": chosen}
                return {"supported": True, "cancelled": True, "path": None}
    except (OSError, subprocess.SubprocessError):
        pass

    return {"supported": False, "cancelled": False, "path": None}
