"""Application configuration and data-directory management."""

from __future__ import annotations

import os
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path


def get_bundle_root() -> Path:
    """Return the read-only bundle root (PyInstaller _MEIPASS when frozen, repo root otherwise)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent


def _default_data_dir() -> Path:
    """Return a writable default data directory (user or shared ProgramData when frozen, ./data in dev)."""
    if getattr(sys, "frozen", False):
        if sys.platform == "win32":
            exe_str = str(Path(sys.executable).resolve()).lower()
            prog_files = [
                os.environ.get("PROGRAMFILES", "").lower(),
                os.environ.get("PROGRAMFILES(X86)", "").lower(),
            ]
            # All-users install under Program Files -> shared C:\ProgramData\Shoebox
            if any(pf and exe_str.startswith(pf) for pf in prog_files):
                prog_data = Path(os.environ.get("PROGRAMDATA") or "C:\\ProgramData")
                return prog_data / "Shoebox"
            base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
            legacy = base / "CollectionsDatabase"
            if legacy.exists():
                return legacy
            return base / "Shoebox"
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / "Shoebox"
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
        legacy = base / "CollectionsDatabase"
        if legacy.exists():
            return legacy
        return base / "Shoebox"
    return Path.cwd() / "data"


@dataclass(frozen=True)
class AppConfig:
    """Runtime configuration resolved from environment or defaults."""

    data_dir: Path
    db_path: Path
    media_dir: Path
    images_dir: Path
    thumbs_dir: Path
    docs_dir: Path
    backups_dir: Path
    secret_key: str
    default_host: str = "127.0.0.1"
    default_port: int = 8000
    session_cookie_name: str = "collections_session"
    session_max_age_seconds: int = 60 * 60 * 24 * 14  # 14 days
    demo_mode: bool = False
    demo_reset_minutes: int = 60

    @property
    def previews_dir(self) -> Path:
        """Return directory holding cached web-sized display previews."""
        return self.media_dir / "previews"

    @property
    def database_url(self) -> str:
        """Return SQLAlchemy SQLite URL for the configured DB path."""
        return f"sqlite:///{self.db_path}"


def _write_private_text(path: Path, content: str) -> None:
    """Create/overwrite a secret file with restrictive owner-only permissions (0600) from creation."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _load_or_create_secret(data_dir: Path) -> str:
    """Persist a random session-signing secret in the data directory."""
    env_secret = os.environ.get("COLLECTIONS_SECRET_KEY")
    if env_secret:
        return env_secret
    secret_file = data_dir / ".secret_key"
    if secret_file.exists():
        val = secret_file.read_text(encoding="utf-8").strip()
        if val:
            return val
    secret = secrets.token_urlsafe(48)
    _write_private_text(secret_file, secret)
    return secret


def load_config(data_dir: Path | str | None = None) -> AppConfig:
    """Build AppConfig and ensure all managed data subdirectories exist."""
    resolved_dir = Path(
        data_dir or os.environ.get("COLLECTIONS_DATA_DIR") or _default_data_dir()
    ).resolve()
    media_dir = resolved_dir / "media"
    images_dir = media_dir / "images"
    thumbs_dir = media_dir / "thumbs"
    previews_dir = media_dir / "previews"
    docs_dir = media_dir / "docs"
    backups_dir = resolved_dir / "backups"

    for d in (resolved_dir, media_dir, images_dir, thumbs_dir, previews_dir, docs_dir, backups_dir):
        d.mkdir(parents=True, exist_ok=True)

    db_path = resolved_dir / "collections.db"
    secret_key = _load_or_create_secret(resolved_dir)
    port = int(os.environ.get("COLLECTIONS_PORT") or os.environ.get("PORT") or "8000")
    host = os.environ.get("COLLECTIONS_HOST", "127.0.0.1")
    demo_mode = os.environ.get("COLLECTIONS_DEMO_MODE", "").strip().lower() in ("1", "true", "yes", "on")
    try:
        demo_reset_minutes = max(5, int(os.environ.get("COLLECTIONS_DEMO_RESET_MINUTES", "60")))
    except ValueError:
        demo_reset_minutes = 60

    return AppConfig(
        data_dir=resolved_dir,
        db_path=db_path,
        media_dir=media_dir,
        images_dir=images_dir,
        thumbs_dir=thumbs_dir,
        docs_dir=docs_dir,
        backups_dir=backups_dir,
        secret_key=secret_key,
        default_host=host,
        default_port=port,
        demo_mode=demo_mode,
        demo_reset_minutes=demo_reset_minutes,
    )
