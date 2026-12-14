"""Tests for authentication, cookies, rate limiting, and role permissions."""

from __future__ import annotations

from app.models import User
from app.security import hash_password


def _complete_setup(client):
    client.post(
        "/setup",
        data={
            "institution_name": "Test Museum",
            "admin_username": "admin",
            "admin_display_name": "Admin",
            "admin_password": "admin-password-123",
            "enable_exhibitions": "true",
            "backup_frequency": "daily",
        },
    )


def test_login_logout_and_role_permissions(client, app_instance):
    _complete_setup(client)

    # Admin can access /settings
    assert client.get("/settings").status_code == 200

    # Logout clears access
    logout_resp = client.post("/logout")
    assert logout_resp.status_code == 303
    assert client.get("/").status_code == 303

    # Create a regular user
    with app_instance.state.session_factory() as db:
        db.add(
            User(
                username="volunteer",
                display_name="Volunteer",
                password_hash=hash_password("volunteer-pass-123"),
                role="user",
                is_active=True,
            )
        )
        db.commit()

    login_resp = client.post(
        "/login",
        data={"username": "volunteer", "password": "volunteer-pass-123"},
    )
    assert login_resp.status_code == 303
    set_cookie = login_resp.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie
    assert "samesite=lax" in set_cookie

    home = client.get("/")
    assert home.status_code == 200
    assert 'href="/settings"' not in home.text

    # Regular user gets 403 on /settings
    assert client.get("/settings").status_code == 403


def test_login_rate_limiting(client):
    _complete_setup(client)
    client.post("/logout")

    for _ in range(8):
        resp = client.post("/login", data={"username": "admin", "password": "wrong"})
        assert resp.status_code == 401

    blocked = client.post("/login", data={"username": "admin", "password": "wrong"})
    assert blocked.status_code == 429
