"""Regression tests for Phase 1 of the Private Practice Conservator Edition."""

from __future__ import annotations

import io

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import select

from app.models import Client, CollectionObject


def _bootstrap(client: TestClient) -> None:
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Harbor Conservation Studio",
            "studio_address": "42 Wharf Rd, Portland, ME",
            "studio_phone": "(207) 555-0142",
            "studio_email": "info@harborcons.example",
            "studio_website": "https://harborcons.example",
            "admin_username": "admin",
            "admin_display_name": "Lead Conservator",
            "admin_password": "StudioPassword123!",
            "backup_frequency": "daily",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303


def test_clients_crud_multi_object_management_inline_create_and_safe_delete(
    client: TestClient, app_instance
) -> None:
    _bootstrap(client)

    # 1. Create a client
    cr = client.post(
        "/clients/new",
        data={
            "name": "Alden Estate Trust",
            "contact_person": "Rachel Holloway",
            "email": "trust@alden.example",
            "phone": "(555) 111-2222",
            "address": "88 Elm Street",
            "notes": "Prefers email updates.",
        },
        follow_redirects=False,
    )
    assert cr.status_code == 303
    cid = int(cr.headers["location"].split("/clients/")[1].split("?")[0])

    # Directory filter finds client
    dir_html = client.get("/clients?q=Holloway").text
    assert "Alden Estate Trust" in dir_html

    # Edit client succeeds, stale version returns 409 conflict
    ok_edit = client.post(
        f"/clients/{cid}/edit",
        data={
            "version": "1",
            "name": "Alden Estate Trust",
            "contact_person": "Rachel H. Holloway",
            "email": "trust@alden.example",
            "phone": "(555) 111-2222",
        },
        follow_redirects=False,
    )
    assert ok_edit.status_code == 303

    stale_edit = client.post(
        f"/clients/{cid}/edit",
        data={
            "version": "1",
            "name": "Stale Overwrite",
            "contact_person": "Nobody",
        },
        follow_redirects=False,
    )
    assert stale_edit.status_code == 409
    assert "Concurrent edit conflict" in stale_edit.text

    # 2. Preselect client via /objects/new?client_id=<cid> and create active + completed objects
    new_form = client.get(f"/objects/new?client_id={cid}").text
    assert f'<option value="{cid}" selected>Alden Estate Trust</option>' in new_form

    r_o1 = client.post(
        "/objects/new",
        data={
            "accession_number": "2026-001",
            "title": "Gilded Mirror",
            "client_id": str(cid),
            "client_reference": "AET-44",
            "status": "In treatment",
        },
        follow_redirects=False,
    )
    r_o2 = client.post(
        "/objects/new",
        data={
            "accession_number": "2026-002",
            "title": "Pastoral Oil Sketch",
            "client_id": str(cid),
            "status": "Completed / Returned",
        },
        follow_redirects=False,
    )
    assert r_o1.status_code == r_o2.status_code == 303
    o1_id = int(r_o1.headers["location"].split("/objects/")[1].split("?")[0])
    o2_id = int(r_o2.headers["location"].split("/objects/")[1].split("?")[0])

    # Create unlinked object and link it to client from /clients/<cid>/objects/add
    r_o3 = client.post(
        "/objects/new",
        data={"accession_number": "2026-003", "title": "Oak Frame", "status": "Intake / Pending"},
        follow_redirects=False,
    )
    o3_id = int(r_o3.headers["location"].split("/objects/")[1].split("?")[0])
    assert (
        client.post(f"/clients/{cid}/objects/add", data={"object_ids": str(o3_id)}, follow_redirects=False).status_code
        == 303
    )

    detail_html = client.get(f"/clients/{cid}").text
    assert "Active objects in studio (2)" in detail_html
    assert "Completed / returned objects (1)" in detail_html
    assert "Gilded Mirror" in detail_html
    assert "Oak Frame" in detail_html
    assert "Pastoral Oil Sketch" in detail_html

    # Unlink o3 without deleting it
    assert (
        client.post(f"/clients/{cid}/objects/{o3_id}/remove", follow_redirects=False).status_code
        == 303
    )
    with app_instance.state.session_factory() as db:
        o3_row = db.get(CollectionObject, o3_id)
        assert o3_row is not None and o3_row.client_id is None

    # Inline client creation when creating an object
    r_inline = client.post(
        "/objects/new",
        data={
            "accession_number": "2026-004",
            "title": "Silk Fan",
            "new_client_name": "Eleanor Whitcomb",
            "status": "In examination",
        },
        follow_redirects=False,
    )
    assert r_inline.status_code == 303
    with app_instance.state.session_factory() as db:
        ew = db.execute(select(Client).where(Client.name == "Eleanor Whitcomb")).scalar_one()
        assert ew is not None

    # Deleting client preserves all linked objects with client_id set to None
    assert client.post(f"/clients/{cid}/delete", follow_redirects=False).status_code == 303
    with app_instance.state.session_factory() as db:
        assert db.get(Client, cid) is None
        assert db.get(CollectionObject, o1_id).client_id is None
        assert db.get(CollectionObject, o2_id).client_id is None


def test_active_vs_completed_tabs_status_transitions_and_client_search(
    client: TestClient,
) -> None:
    _bootstrap(client)

    client.post("/clients/new", data={"name": "Mercer Gallery"}, follow_redirects=False)
    r_act = client.post(
        "/objects/new",
        data={
            "accession_number": "2026-101",
            "title": "Active Landscape Painting",
            "new_client_name": "Mercer Gallery",
            "client_reference": "MG-2026-7",
            "status": "In treatment",
        },
        follow_redirects=False,
    )
    r_done = client.post(
        "/objects/new",
        data={
            "accession_number": "2026-102",
            "title": "Returned Ceramic Vase",
            "new_client_name": "Mercer Gallery",
            "status": "Completed / Returned",
        },
        follow_redirects=False,
    )
    act_id = int(r_act.headers["location"].split("/objects/")[1].split("?")[0])
    done_id = int(r_done.headers["location"].split("/objects/")[1].split("?")[0])

    # Active front view excludes Completed / Returned; /completed shows only Completed / Returned
    active_html = client.get("/").text
    assert "Active Landscape Painting" in active_html
    assert "Returned Ceramic Vase" not in active_html

    comp_html = client.get("/completed").text
    assert "Returned Ceramic Vase" in comp_html
    assert "Active Landscape Painting" not in comp_html

    # `client:` prefix and `scope=client` work on both tabs
    assert "Active Landscape Painting" in client.get("/?q=client:Mercer").text
    assert "Returned Ceramic Vase" not in client.get("/?q=client:Mercer").text
    assert "Returned Ceramic Vase" in client.get("/completed?q=Mercer&scope=client").text

    # Quick complete & reopen transitions
    assert client.post(f"/objects/{act_id}/status", data={"status": "Completed / Returned"}).status_code == 303
    assert "Active Landscape Painting" not in client.get("/").text
    assert "Active Landscape Painting" in client.get("/completed").text

    assert client.post(f"/objects/{done_id}/status", data={"status": "In treatment"}).status_code == 303
    assert "Returned Ceramic Vase" in client.get("/").text

    # Exports include Client and Client Ref #
    csv_text = client.get("/settings/export?format=csv&export_scope=full").content.decode("utf-8-sig")
    assert "Client" in csv_text
    assert "Client Ref #" in csv_text
    assert "Mercer Gallery" in csv_text
    assert "MG-2026-7" in csv_text

    xlsx_bytes = client.get("/settings/export?format=xlsx&export_scope=full").content
    wb = load_workbook(io.BytesIO(xlsx_bytes))
    ws = wb.active
    assert ws is not None
    header_row = [cell.value for cell in ws[1]]
    assert "Client" in header_row
    assert "Client Ref #" in header_row


def test_studio_profile_settings_and_removed_museum_routes_return_404(
    client: TestClient,
) -> None:
    _bootstrap(client)

    # Save valid studio profile settings
    ok = client.post(
        "/settings/general",
        data={
            "institution_name": "Harbor Art Conservation",
            "studio_address": "100 Pier St, Portland, ME",
            "studio_phone": "(207) 555-9999",
            "studio_email": "hello@harborart.example",
            "studio_website": "https://harborart.example",
            "studio_accent_color": "#1e5a4c",
            "default_dropoff_terms": "Custom drop-off clause.",
            "default_return_terms": "Custom return clause.",
            "port": "8000",
        },
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert "msg=general_saved" in ok.headers["location"]

    page = client.get("/settings").text
    assert "Harbor Art Conservation" in page
    assert "#1e5a4c" in page
    assert "Custom drop-off clause." in page
    assert "Custom return clause." in page

    # Invalid hex accent color is rejected cleanly
    bad = client.post(
        "/settings/general",
        data={
            "institution_name": "Harbor Art Conservation",
            "studio_accent_color": "not-a-hex",
            "port": "8000",
        },
        follow_redirects=False,
    )
    assert bad.status_code == 303
    assert "err=" in bad.headers["location"]

    # All removed museum routes return 404
    for removed in (
        "/exhibitions",
        "/loans",
        "/accessions",
        "/settings/features",
        "/settings/deaccessioned",
    ):
        assert client.get(removed).status_code == 404, f"{removed} did not return 404"
