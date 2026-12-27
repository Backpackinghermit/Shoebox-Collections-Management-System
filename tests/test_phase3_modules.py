"""Phase 3 tests: General Lists, Saved Views, and per-user Recent history."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.models import User
from app.security import hash_password


def _setup_app_with_sample_objects(client: TestClient, app_instance) -> tuple[int, int, int]:
    """Initialize app with 2 users and 3 sample objects."""
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Oakridge Conservation Studio",
            "admin_username": "admin",
            "admin_display_name": "Ada Conservator",
            "admin_password": "admin-password-123",
            "backup_frequency": "daily",
        },
    )
    assert resp.status_code == 303

    with app_instance.state.session_factory() as db:
        db.add(
            User(
                username="volunteer",
                display_name="Sam Assistant",
                password_hash=hash_password("volunteer-password-123"),
                role="user",
                is_active=True,
            )
        )
        db.commit()

    oids: list[int] = []
    samples = [
        ("2026.014.003", "Wedding Ring Quilt", "Cotton, indigo dye", "In treatment"),
        ("2026.022.001", "Woven Coverlet", "Wool and indigo linen", "Intake / Pending"),
        ("2026.003.008", "Surveyor Compass", "Brass and glass", "In examination"),
    ]
    for acc, title, medium, status in samples:
        r = client.post(
            "/objects/new",
            data={
                "accession_number": acc,
                "title": title,
                "medium": medium,
                "status": status,
            },
        )
        assert r.status_code == 303
        oids.append(int(r.headers["location"].split("/objects/")[1].split("?")[0]))

    return oids[0], oids[1], oids[2]


def test_general_lists_saved_views_and_recent_per_user(client: TestClient, app_instance) -> None:
    oid1, oid2, oid3 = _setup_app_with_sample_objects(client, app_instance)

    # Create a static list pre-populated with "Start with: selected"
    new_list_resp = client.post(
        "/objects/views/new",
        data={
            "name": "Textile Conservation Batch",
            "description": "Priority textiles for review",
            "start_with": "selected",
            "selected_ids": f"{oid1},{oid2}",
        },
    )
    assert new_list_resp.status_code == 303
    list_url = new_list_resp.headers["location"]
    list_id = int(list_url.split("list:")[1].split("&")[0])

    list_page = client.get(f"/?view=list:{list_id}")
    assert list_page.status_code == 200
    assert "Textile Conservation Batch" in list_page.text
    assert "Wedding Ring Quilt" in list_page.text
    assert "Woven Coverlet" in list_page.text
    assert "Surveyor Compass" not in list_page.text

    # Rename list and remove oid2 without deleting oid2 from catalog
    assert client.post(
        f"/objects/lists/{list_id}/edit",
        data={"name": "Indigo Textiles", "description": "Updated"},
    ).status_code == 303
    assert client.post(f"/objects/lists/{list_id}/remove/{oid2}").status_code == 303

    after_remove = client.get(f"/?view=list:{list_id}")
    assert "Indigo Textiles" in after_remove.text
    assert "Wedding Ring Quilt" in after_remove.text
    assert "Woven Coverlet" not in after_remove.text
    assert client.get(f"/objects/{oid2}").status_code == 200

    # Create a dynamic saved view for q="Brass"
    sv_resp = client.post(
        "/objects/views/new",
        data={
            "name": "Brass Instruments",
            "start_with": "saved_view",
            "search_q": "Brass",
            "search_scope": "all",
        },
    )
    assert sv_resp.status_code == 303
    sv_page = client.get(sv_resp.headers["location"])
    assert "Surveyor Compass" in sv_page.text
    assert "Wedding Ring Quilt" not in sv_page.text

    # Delete static list -> objects survive
    assert client.post(f"/objects/lists/{list_id}/delete").status_code == 303
    assert client.get(f"/objects/{oid1}").status_code == 200

    # Verify Recent tab tracks viewed & edited objects per user
    client.get(f"/objects/{oid3}")
    recent_admin = client.get("/recent")
    assert recent_admin.status_code == 200
    assert "Wedding Ring Quilt" in recent_admin.text
    assert "Surveyor Compass" in recent_admin.text

    # Assistant user starts with an empty Recent history until they view an object
    with TestClient(app_instance, follow_redirects=False) as vol_client:
        vol_client.post("/login", data={"username": "volunteer", "password": "volunteer-password-123"})
        vol_recent_empty = vol_client.get("/recent")
        assert "You haven’t created or edited any objects yet." in vol_recent_empty.text
        vol_client.get(f"/objects/{oid1}")
        vol_recent_after = vol_client.get("/recent")
        assert "Wedding Ring Quilt" in vol_recent_after.text
