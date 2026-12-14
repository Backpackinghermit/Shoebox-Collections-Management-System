"""Tests for Quick Foundations: pre-migration DB backup and read-only viewer role."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import run_migrations


def _bootstrap_admin(client: TestClient) -> None:
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Foundations Museum",
            "admin_username": "admin",
            "admin_display_name": "Admin User",
            "admin_password": "AdminPassword123!",
            "enable_exhibitions": "true",
            "backup_frequency": "daily",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303


def test_pre_migration_backup_created_when_pending_and_skipped_when_current(
    client: TestClient, app_instance
) -> None:
    _bootstrap_admin(client)
    cfg = app_instance.state.config

    # Already at head -> running migrations again should NOT create a pre_migration backup
    before = list(cfg.backups_dir.glob("pre_migration_*.db"))
    run_migrations(cfg)
    after_noop = list(cfg.backups_dir.glob("pre_migration_*.db"))
    assert len(after_noop) == len(before)

    # Simulate an older alembic_version pointing to the first revision (before accession_date)
    # Use a temporary copy so we don't break the live schema, or test _backup_db_before_migration directly
    from alembic.config import Config as AlembicConfig
    from app.config import get_bundle_root
    from app.main import _backup_db_before_migration

    alembic_cfg = AlembicConfig(str(get_bundle_root() / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(get_bundle_root() / "migrations"))
    alembic_cfg.set_main_option("sqlalchemy.url", cfg.database_url)

    conn = sqlite3.connect(str(cfg.db_path))
    try:
        orig_rev = conn.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()[0]
        conn.execute("UPDATE alembic_version SET version_num = 'cf364cc428d6'")
        conn.commit()
    finally:
        conn.close()

    try:
        bkp = _backup_db_before_migration(cfg, alembic_cfg)
        assert bkp is not None
        assert bkp.is_file()
        assert bkp.name.startswith("pre_migration_cf364cc428d6_")
    finally:
        conn = sqlite3.connect(str(cfg.db_path))
        try:
            conn.execute("UPDATE alembic_version SET version_num = ?", (orig_rev,))
            conn.commit()
        finally:
            conn.close()


def test_viewer_role_is_read_only_across_routes_and_ui(client: TestClient) -> None:
    _bootstrap_admin(client)

    # Admin creates an object and a viewer account
    obj_resp = client.post(
        "/objects/new",
        data={
            "accession_number": "2026.900",
            "title": "Read-Only Test Vase",
            "status": "In storage",
        },
        follow_redirects=False,
    )
    assert obj_resp.status_code == 303
    obj_url = obj_resp.headers["location"].split("?")[0]

    u_resp = client.post(
        "/settings/users/create",
        data={
            "username": "guestviewer",
            "display_name": "Guest Viewer",
            "email": "viewer@example.org",
            "role": "viewer",
            "password": "ViewerPassword123!",
        },
        follow_redirects=False,
    )
    assert u_resp.status_code == 303
    assert "msg=user_created" in u_resp.headers["location"]

    # Log out admin, log in as viewer
    client.post("/logout")
    login_resp = client.post(
        "/login",
        data={"username": "guestviewer", "password": "ViewerPassword123!"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 303

    # Viewer can browse objects, detail page, and profile
    home = client.get("/")
    assert home.status_code == 200
    assert "Read-Only Test Vase" in home.text
    assert "+ Add object" not in home.text

    detail = client.get(obj_url)
    assert detail.status_code == 200
    assert "Read-Only Test Vase" in detail.text
    assert "?tab=overview&amp;edit=1" not in detail.text

    prof = client.get("/profile")
    assert prof.status_code == 200
    assert "Viewer (read-only)" in prof.text

    # Viewer can still save their own column preferences
    col_resp = client.post("/objects/columns", data={"columns": ["maker", "status"]}, follow_redirects=False)
    assert col_resp.status_code == 303

    # Viewer is blocked with 403 on all collection write endpoints
    assert client.post("/objects/new", data={"accession_number": "X.1", "title": "Nope"}).status_code == 403
    assert client.post(f"{obj_url}/edit", data={"version": "1", "title": "Hacked"}).status_code == 403
    assert client.post(f"{obj_url}/status", data={"status": "On view"}).status_code == 403
    assert client.post("/settings/general", data={"institution_name": "Hacked"}).status_code == 403
