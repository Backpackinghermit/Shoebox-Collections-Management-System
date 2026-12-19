"""Tests for the first-run setup wizard."""

from __future__ import annotations

from app.modules import get_enabled_modules


def test_unconfigured_app_redirects_to_setup(client):
    resp = client.get("/")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/setup"

    setup_page = client.get("/setup")
    assert setup_page.status_code == 200
    assert "Let’s set up your collection" in setup_page.text


def test_complete_setup_creates_admin_and_flags(client, app_instance):
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Oakridge Historical Society",
            "admin_username": "curator",
            "admin_display_name": "Chief Curator",
            "admin_password": "correct-horse-battery",
            "enable_exhibitions": "true",
            "backup_frequency": "weekly",
        },
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"
    assert app_instance.state.config.session_cookie_name in resp.cookies

    with app_instance.state.session_factory() as db:
        flags = get_enabled_modules(db)
        assert flags == {
            "exhibitions": True,
            "loans": False,
            "accessions": False,
            "condition_reports": False,
        }

    # Setup cannot be re-run once completed
    revisit = client.get("/setup")
    assert revisit.status_code == 303
    assert revisit.headers["location"] == "/"

    # Logged-in admin sees All Objects and Settings gear
    home = client.get("/")
    assert home.status_code == 200
    assert "Oakridge Historical Society" in home.text
    assert 'href="/settings"' in home.text
    assert 'href="/exhibitions"' in home.text
    assert 'href="/loans"' not in home.text


def test_setup_shows_and_enables_all_optional_modules(client, app_instance):
    setup_page = client.get("/setup")
    assert setup_page.status_code == 200
    assert 'name="enable_exhibitions"' in setup_page.text
    assert 'name="enable_loans"' in setup_page.text
    assert 'name="enable_accessions"' in setup_page.text
    assert 'name="enable_condition_reports"' in setup_page.text
    assert "Accession Lots" in setup_page.text
    assert "Condition History" in setup_page.text

    resp = client.post(
        "/setup",
        data={
            "institution_name": "Full Feature Museum",
            "admin_username": "director",
            "admin_display_name": "Director",
            "admin_password": "very-strong-password",
            "enable_exhibitions": "true",
            "enable_loans": "true",
            "enable_accessions": "true",
            "enable_condition_reports": "true",
            "backup_frequency": "daily",
        },
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"

    with app_instance.state.session_factory() as db:
        flags = get_enabled_modules(db)
        assert flags == {
            "exhibitions": True,
            "loans": True,
            "accessions": True,
            "condition_reports": True,
        }
