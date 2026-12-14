"""Tests for Accession Lots (optional module), Object Parts, and Condition History & Checks (optional module)."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import CollectionObject, Location, LocationHistory


def _bootstrap(client: TestClient) -> None:
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Expansion Test Museum",
            "admin_username": "admin",
            "admin_display_name": "Admin",
            "admin_password": "AdminPassword123!",
            "enable_exhibitions": "true",
            "backup_frequency": "daily",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303


def _create_obj(client: TestClient, acc: str, title: str) -> int:
    resp = client.post(
        "/objects/new",
        data={"accession_number": acc, "title": title, "status": "In storage"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    return int(resp.headers["location"].split("/objects/")[1].split("?")[0])


def test_accession_lots_toggle_crud_and_linking(client: TestClient) -> None:
    _bootstrap(client)
    oid = _create_obj(client, "2026.100", "Silver Spoon")

    # Disabled by default
    assert client.get("/accessions").status_code == 404

    # Enable via Settings -> Features
    tog = client.post("/settings/features/accessions/toggle", data={"enabled": "true"}, follow_redirects=False)
    assert tog.status_code == 303
    assert client.get("/accessions").status_code == 200

    # Create accession lot
    cr = client.post(
        "/accessions/new",
        data={
            "accession_number": "2026.1",
            "date_accessioned": "2026-06-01",
            "source_name": "Estate of E. Vance",
            "acquisition_method": "Bequest",
            "transfer_documented": "true",
            "credit_line": "Bequest of E. Vance",
        },
        follow_redirects=False,
    )
    assert cr.status_code == 303
    lot_id = int(cr.headers["location"].split("id=")[1].split("&")[0])

    # Picker search finds the unlinked object
    picker = client.get(f"/accessions/picker?accession_id={lot_id}&q=Silver")
    assert picker.status_code == 200
    assert "Silver Spoon" in picker.text

    # Link existing object via comma-separated accession_numbers (same as Exhibitions picker)
    add = client.post(
        f"/accessions/{lot_id}/objects/add",
        data={"accession_numbers": "2026.100"},
        follow_redirects=False,
    )
    assert add.status_code == 303

    # Create a brand-new object directly inside the accession lot
    new_in_lot = client.post(
        f"/accessions/{lot_id}/objects/new",
        data={"accession_number": "2026.1.1", "title": "Gold Locket", "status": "In storage"},
        follow_redirects=False,
    )
    assert new_in_lot.status_code == 303

    page = client.get(f"/accessions?id={lot_id}")
    assert page.status_code == 200
    assert "Silver Spoon" in page.text
    assert "Gold Locket" in page.text
    assert "Estate of E. Vance" in page.text

    # Object detail page shows the accession lot chip under "In these lists"
    obj_page = client.get(f"/objects/{oid}")
    assert obj_page.status_code == 200
    assert "Lot: 2026.1" in obj_page.text

    # Toggle OFF hides without deleting; toggle ON restores
    client.post("/settings/features/accessions/toggle", data={"enabled": "false"}, follow_redirects=False)
    assert client.get("/accessions").status_code == 404
    client.post("/settings/features/accessions/toggle", data={"enabled": "true"}, follow_redirects=False)
    assert "Silver Spoon" in client.get(f"/accessions?id={lot_id}").text


def test_object_parts_and_move_parts_with_parent(client: TestClient, app_instance) -> None:
    _bootstrap(client)
    parent_id = _create_obj(client, "2026.5", "Ceramic Teapot")

    # Add a child part
    pr = client.post(
        f"/objects/{parent_id}/parts/new",
        data={"accession_number": "2026.5a", "title": "Ceramic Teapot Lid"},
        follow_redirects=False,
    )
    assert pr.status_code == 303

    parent_page = client.get(f"/objects/{parent_id}")
    assert parent_page.status_code == 200
    assert "2026.5a" in parent_page.text
    assert "Ceramic Teapot Lid" in parent_page.text

    with app_instance.state.session_factory() as db:
        part = db.execute(
            select(CollectionObject).where(CollectionObject.accession_number == "2026.5a")
        ).scalar_one()
        assert part.parent_object_id == parent_id
        part_id = part.id
        loc = Location(name="Shelf C", full_path="Shelf C", is_active=True)
        db.add(loc)
        db.commit()
        loc_id = loc.id

    # Part page links back to parent
    part_page = client.get(f"/objects/{part_id}")
    assert "Part of" in part_page.text
    assert "Ceramic Teapot" in part_page.text

    # Move parent with move_parts=true -> both parent and part move + get LocationHistory
    mv = client.post(
        f"/objects/{parent_id}/move",
        data={"to_location_id": str(loc_id), "reason": "Gallery rotation", "move_parts": "true"},
        follow_redirects=False,
    )
    assert mv.status_code == 303

    with app_instance.state.session_factory() as db:
        p_obj = db.get(CollectionObject, parent_id)
        c_obj = db.get(CollectionObject, part_id)
        assert p_obj is not None and p_obj.current_location_id == loc_id
        assert c_obj is not None and c_obj.current_location_id == loc_id
        hist = list(db.execute(select(LocationHistory)).scalars().all())
        assert len(hist) == 2


def test_condition_reports_module_and_ics_export(client: TestClient) -> None:
    _bootstrap(client)
    oid = _create_obj(client, "2026.77", "Oil Painting")

    # Disabled by default
    assert client.get("/condition-checks").status_code == 404

    # Enable via Settings -> Features
    client.post("/settings/features/condition_reports/toggle", data={"enabled": "true"}, follow_redirects=False)
    assert client.get("/condition-checks").status_code == 200

    next_dt = (date.today() + timedelta(days=10)).isoformat()
    log_resp = client.post(
        f"/objects/{oid}/condition-reports/new",
        data={
            "checked_date": date.today().isoformat(),
            "overall_condition": "Fair",
            "examiner": "Dr. Conservator",
            "summary_notes": "Minor craquelure near lower edge.",
            "recommended_actions": "Monitor humidity.",
            "priority": "Soon",
            "next_check_date": next_dt,
        },
        follow_redirects=False,
    )
    assert log_resp.status_code == 303

    cond_tab = client.get(f"/objects/{oid}?tab=condition")
    assert cond_tab.status_code == 200
    assert "Minor craquelure near lower edge." in cond_tab.text
    assert "Dr. Conservator" in cond_tab.text

    checks_page = client.get("/condition-checks")
    assert checks_page.status_code == 200
    assert "2026.77" in checks_page.text
    assert "Oil Painting" in checks_page.text

    ics = client.get("/condition-checks/export.ics")
    assert ics.status_code == 200
    assert "text/calendar" in ics.headers["content-type"]
    assert "BEGIN:VCALENDAR" in ics.text
    assert "Condition check: 2026.77 - Oil Painting" in ics.text
