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
            "vocabularies": False,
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
    assert 'name="enable_vocabularies"' in setup_page.text
    assert "Accession Lots" in setup_page.text
    assert "Condition History" in setup_page.text
    assert "Controlled Vocabularies" in setup_page.text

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
            "enable_vocabularies": "true",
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
            "vocabularies": True,
        }


def test_setup_and_settings_feature_presets(client, app_instance):
    setup_page = client.get("/setup")
    assert setup_page.status_code == 200
    assert "Simple catalog" in setup_page.text
    assert "Historical society / museum" in setup_page.text
    assert "Archive / special collections" in setup_page.text
    assert "Full suite (enable all)" in setup_page.text
    assert "Customize individual features" in setup_page.text
    assert "Enable all" in setup_page.text

    # Complete setup with Simple catalog (all optional modules off)
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Preset Test Museum",
            "admin_username": "admin",
            "admin_display_name": "Admin",
            "admin_password": "very-strong-password",
            "backup_frequency": "daily",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    features_page = client.get("/settings/features")
    assert features_page.status_code == 200
    assert "Quick presets" in features_page.text

    # Apply "archive" preset
    r_arch = client.post("/settings/features/preset/archive", follow_redirects=False)
    assert r_arch.status_code == 303
    assert "msg=preset_applied" in r_arch.headers["location"]
    with app_instance.state.session_factory() as db:
        assert get_enabled_modules(db) == {
            "exhibitions": False,
            "loans": False,
            "accessions": True,
            "condition_reports": False,
            "vocabularies": True,
        }

    # Apply "all" preset (enable all)
    r_all = client.post("/settings/features/preset/all", follow_redirects=False)
    assert r_all.status_code == 303
    with app_instance.state.session_factory() as db:
        assert all(get_enabled_modules(db).values())

    # Apply "simple" preset (minimal)
    r_min = client.post("/settings/features/preset/simple", follow_redirects=False)
    assert r_min.status_code == 303
    with app_instance.state.session_factory() as db:
        assert not any(get_enabled_modules(db).values())

    # Unknown preset redirects cleanly with an error
    r_bad = client.post("/settings/features/preset/nonexistent", follow_redirects=False)
    assert r_bad.status_code == 303
    assert "err=" in r_bad.headers["location"]
