"""Tests for the first-run studio setup wizard."""

from __future__ import annotations

from app.services.setup_service import get_studio_profile


def test_unconfigured_app_redirects_to_setup(client):
    resp = client.get("/")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/setup"

    setup_page = client.get("/setup")
    assert setup_page.status_code == 200
    assert "Let’s set up your conservation studio" in setup_page.text


def test_complete_setup_creates_admin_and_studio_profile(client, app_instance):
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Oakridge Conservation Studio",
            "studio_address": "100 Main St, Suite 2, Oakridge, OH",
            "studio_phone": "(555) 123-4567",
            "studio_email": "studio@oakridge.example",
            "studio_website": "https://oakridge.example",
            "admin_username": "conservator",
            "admin_display_name": "Lead Conservator",
            "admin_password": "correct-horse-battery",
            "backup_frequency": "weekly",
        },
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"
    assert app_instance.state.config.session_cookie_name in resp.cookies

    with app_instance.state.session_factory() as db:
        profile = get_studio_profile(db)
        assert profile["institution_name"] == "Oakridge Conservation Studio"
        assert profile["studio_address"] == "100 Main St, Suite 2, Oakridge, OH"
        assert profile["studio_phone"] == "(555) 123-4567"
        assert profile["studio_email"] == "studio@oakridge.example"
        assert profile["studio_website"] == "https://oakridge.example"
        assert profile["studio_accent_color"] == "#2f7a68"

    # Setup cannot be re-run once completed
    revisit = client.get("/setup")
    assert revisit.status_code == 303
    assert revisit.headers["location"] == "/"

    # Logged-in admin sees conservator studio top tabs and Settings gear
    home = client.get("/")
    assert home.status_code == 200
    assert "Oakridge Conservation Studio" in home.text
    assert 'href="/settings"' in home.text
    assert 'href="/clients"' in home.text
    assert 'href="/completed"' in home.text
    assert 'href="/exhibitions"' not in home.text
    assert 'href="/loans"' not in home.text
    assert client.get("/settings/features").status_code == 404
    assert client.get("/settings/deaccessioned").status_code == 404

