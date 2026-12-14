"""Tests for Public Demo Mode (auto-seed, 1-click login, demo banner, and security lockdowns)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app


def test_demo_mode_autoseed_one_click_login_and_lockdowns(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("COLLECTIONS_DEMO_MODE", "true")
    app = create_app(data_dir=tmp_path / "demo_data", auto_migrate=True, enable_scheduler=False)

    with TestClient(app, base_url="http://demo.example.org") as client:
        # /login renders 1-click demo buttons and demo banner (no /setup needed)
        login_page = client.get("/login")
        assert login_page.status_code == 200
        assert "Public Demo Mode" in login_page.text
        assert "Enter Demo as Administrator" in login_page.text

        # 1-click login as admin works
        r = client.post("/login/demo", data={"role": "admin"}, follow_redirects=False)
        assert r.status_code == 303
        home = client.get("/")
        assert home.status_code == 200
        assert "Public Demo Mode" in home.text

        # Dangerous / host-machine endpoints are blocked with 403 in demo mode
        assert client.get("/settings/fs/browse").status_code == 403
        assert client.post("/settings/fs/pick").status_code == 403
        assert client.post("/settings/backup/restore").status_code == 403
        assert client.post("/settings/general", data={"institution_name": "Hacked"}).status_code == 403
        assert client.post("/profile/password", data={"current_password": "a", "new_password": "b"}).status_code == 403
        assert client.post("/settings/features/exhibitions/erase", data={"confirm_text": "ERASE"}).status_code == 403

        # 1-click login as viewer works and is read-only
        client.post("/logout")
        rv = client.post("/login/demo", data={"role": "viewer"}, follow_redirects=False)
        assert rv.status_code == 303
        assert client.post("/objects/new", data={"accession_number": "X.1", "title": "Nope"}).status_code == 403
