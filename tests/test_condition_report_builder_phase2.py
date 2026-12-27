"""Phase 2 tests: Integrated Condition Report Builder, SVG Photo Annotator, and Print/PDF view."""

from __future__ import annotations

import io
import json
import re
from datetime import date

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from app.models import CollectionObject, ConditionReport, ObjectDocument, ObjectImage


def _make_png_bytes(width: int = 400, height: int = 300, color: tuple[int, int, int] = (80, 130, 110)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _setup_studio_and_object(client: TestClient) -> tuple[int, int]:
    r = client.post(
        "/setup",
        data={
            "institution_name": "Harbor Conservation Studio",
            "studio_address": "123 Wharf Way, Salem, MA",
            "studio_phone": "555-0199",
            "studio_email": "studio@harbor.example",
            "studio_website": "harbor.example",
            "studio_accent_color": "#1e5f52",
            "admin_username": "admin",
            "admin_display_name": "Elena Conservator",
            "admin_password": "admin-password-123",
            "backup_frequency": "manual",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303

    sr = client.post(
        "/settings/general",
        data={
            "institution_name": "Harbor Conservation Studio",
            "studio_address": "123 Wharf Way, Salem, MA",
            "studio_phone": "555-0199",
            "studio_email": "studio@harbor.example",
            "studio_website": "harbor.example",
            "studio_accent_color": "#1e5f52",
            "port": "8000",
        },
        follow_redirects=False,
    )
    assert sr.status_code == 303

    cl_r = client.post(
        "/clients/new",
        data={
            "name": "Essex Historical Society",
            "contact_person": "Marcus Hale",
            "email": "mhale@essex.example",
            "phone": "555-0142",
        },
        follow_redirects=False,
    )
    assert cl_r.status_code == 303
    cid = int(cl_r.headers["location"].split("/clients/")[1].split("?")[0])

    obj_r = client.post(
        "/objects/new",
        data={
            "accession_number": "HC-2026-001",
            "client_id": str(cid),
            "client_reference": "EHS-99",
            "title": "Gilded Federal Mirror",
            "maker": "Unknown Boston maker",
            "date_display": "c. 1810",
            "medium": "Gilded pine, eglomise glass",
            "dimensions": "92 x 48 cm",
            "description": "Rectangular looking glass with eagle crest.",
            "condition": "Good",
        },
        follow_redirects=False,
    )
    assert obj_r.status_code == 303
    oid = int(obj_r.headers["location"].split("/objects/")[1].split("?")[0])
    return cid, oid


def _extract_script_json(html: str, elem_id: str) -> dict | list:
    pattern = rf'<script[^>]*id="{re.escape(elem_id)}"[^>]*>(.*?)</script>'
    m = re.search(pattern, html, flags=re.DOTALL)
    assert m is not None, f"Missing JSON script tag #{elem_id}"
    return json.loads(m.group(1))


def test_builder_prepopulates_studio_client_object_and_excludes_proposal_and_dropoff(
    client: TestClient,
) -> None:
    _, oid = _setup_studio_and_object(client)

    resp = client.get(f"/objects/{oid}/condition-reports/builder")
    assert resp.status_code == 200
    assert "New Condition Report" in resp.text
    assert "Treatment Proposal" not in resp.text
    assert "Drop-off PDF" not in resp.text
    assert 'id="cr-photo-picker-modal"' in resp.text
    assert 'id="cr-open-general-picker"' in resp.text
    assert 'id="cr-dz"' not in resp.text
    assert 'id="cr-obj-picker"' not in resp.text
    assert "+ Photo" in resp.text

    data = _extract_script_json(resp.text, "cr-initial-data")
    assert isinstance(data, dict)
    assert data["lh"] == [
        "Harbor Conservation Studio",
        "123 Wharf Way, Salem, MA",
        "555-0199",
        "studio@harbor.example",
        "harbor.example",
    ]
    assert data["ac"] == "#1e5f52"

    by_key = {b["k"]: b["v"] for s in data["s"] for b in s["b"] if b.get("k")}
    assert by_key["num"] == "CR-HC-2026-001-1"
    assert by_key["exam"] == "Elena Conservator"
    assert by_key["client"] == "Essex Historical Society"
    assert by_key["contact"] == "Marcus Hale"
    assert by_key["email"] == "mhale@essex.example"
    assert by_key["phone"] == "555-0142"
    assert by_key["acc"] == "HC-2026-001"
    assert by_key["client_ref"] == "EHS-99"
    assert by_key["title"] == "Gilded Federal Mirror"
    assert by_key["maker"] == "Unknown Boston maker"
    assert by_key["period"] == "c. 1810"
    assert by_key["mat"] == "Gilded pine, eglomise glass"
    assert by_key["dim"] == "92 x 48 cm"
    assert by_key["desc"] == "Rectangular looking glass with eagle crest."
    assert {"sum", "struct", "surf", "rec"}.issubset(set(by_key.keys()))


def test_upload_photo_and_save_annotated_overall_details_report_and_print(
    client: TestClient,
    app_instance,
) -> None:
    _, oid = _setup_studio_and_object(client)

    # Create a second object so we can test cross-object image_id rejection
    other_r = client.post(
        "/objects/new",
        data={"accession_number": "HC-2026-002", "title": "Other Vase"},
        follow_redirects=False,
    )
    other_oid = int(other_r.headers["location"].split("/objects/")[1].split("?")[0])
    other_up = client.post(
        f"/objects/{other_oid}/condition-reports/upload-photo",
        files=[("file", ("other.png", _make_png_bytes(color=(10, 10, 10)), "image/png"))],
    )
    assert other_up.status_code == 200
    other_img_id = other_up.json()["uploaded"][0]["image_id"]

    # Reject disguised non-image upload
    bad_up = client.post(
        f"/objects/{oid}/condition-reports/upload-photo",
        files=[("file", ("evil.html", b"<script>alert(1)</script>", "text/html"))],
    )
    assert bad_up.status_code == 400
    assert bad_up.json()["errors"]

    # Upload 2 valid photos straight from the builder
    up = client.post(
        f"/objects/{oid}/condition-reports/upload-photo",
        files=[
            ("file", ("overall.png", _make_png_bytes(600, 400, (120, 90, 60)), "image/png")),
            ("file", ("detail.png", _make_png_bytes(400, 400, (180, 140, 80)), "image/png")),
        ],
    )
    assert up.status_code == 200
    uploaded = up.json()["uploaded"]
    assert len(uploaded) == 2
    img_overall_id = uploaded[0]["image_id"]
    img_detail_id = uploaded[1]["image_id"]

    # Build payload with all 5 SVG annotation types, Overall+Details link, inline photo, and bogus foreign image
    builder_data = _extract_script_json(
        client.get(f"/objects/{oid}/condition-reports/builder").text,
        "cr-initial-data",
    )
    assert isinstance(builder_data, dict)
    target_block_id = None
    for s in builder_data["s"]:
        for b in s["b"]:
            if b.get("k") == "why":
                b["v"] = "Pre-treatment survey"
            elif b.get("k") == "sum":
                b["v"] = "Active flaking along upper cornice."
                target_block_id = b["id"]
            elif b.get("k") == "surf":
                b["v"] = "Oxidized bronze paint over water gilding."
            elif b.get("k") == "rec":
                b["v"] = "Store upright in padded crate."
    builder_data["s"].append(
        {
            "id": "s_custom",
            "t": "Pigment Analysis",
            "pb": True,
            "b": [
                {
                    "id": "b_xrf",
                    "k": "",
                    "l": "XRF Reading",
                    "t": "area",
                    "v": "Detected vermilion cinnabar pigment under UV.",
                }
            ],
        }
    )
    builder_data["p"] = [
        {
            "id": "p_ov",
            "image_id": img_overall_id,
            "cap": "Front overall before treatment",
            "lay": "g",  # Should auto-upgrade to "o" because ann links to p_det!
            "at": None,
            "ann": [
                {"id": "a1", "type": "pin", "label": "A", "color": "#d93025", "note": "Gilding loss at crest", "detailId": "p_det", "x": 1.4, "y": -0.2},
                {"id": "a2", "type": "circle", "label": "B", "color": "#e67c00", "note": "Hairline crack", "detailId": None, "x1": 0.2, "y1": 0.3, "x2": 0.4, "y2": 0.5},
                {"id": "a3", "type": "rect", "label": "C", "color": "#1a73e8", "note": "Label adhesive", "detailId": None, "x1": 0.5, "y1": 0.5, "x2": 0.7, "y2": 0.8},
                {"id": "a4", "type": "arrow", "label": "D", "color": "#1e8e3e", "note": "Loose molding", "detailId": None, "x1": 0.1, "y1": 0.8, "x2": 0.3, "y2": 0.7},
                {"id": "a5", "type": "free", "label": "E", "color": "#8e24aa", "note": "Abrasion zone", "detailId": None, "pts": [[0.2, 0.2], [0.25, 0.22], [0.3, 0.24]]},
            ],
        },
        {
            "id": "p_det",
            "image_id": img_detail_id,
            "cap": "Raking light detail of eagle wing",
            "lay": "g",
            "at": None,
            "ann": [],
        },
        {
            "id": "p_inline",
            "image_id": img_detail_id,
            "cap": "Inline summary reference",
            "lay": "g",
            "at": target_block_id,
            "ann": [],
        },
        {
            "id": "p_sec_inline",
            "image_id": img_detail_id,
            "cap": "Section inline reference",
            "lay": "g",
            "at": "s_custom",
            "ann": [],
        },
        {
            "id": "p_foreign",
            "image_id": other_img_id,
            "cap": "Should be stripped",
            "lay": "g",
            "at": None,
            "ann": [],
        },
    ]

    save_r = client.post(
        f"/objects/{oid}/condition-reports/builder",
        data={
            "report_data_json": json.dumps(builder_data),
            "title": "Pre-Treatment Condition Report",
            "overall_condition": "Poor",
            "priority": "High",
            "next_check_date": "2027-03-01",
            "needs_conservation": "true",
            "status": "final",
            "after_save": "finish",
        },
        files={"attachment": ("bench_notes.txt", b"Signed bench sheet.", "text/plain")},
        follow_redirects=False,
    )
    assert save_r.status_code == 303
    assert f"/objects/{oid}?tab=condition&msg=saved" == save_r.headers["location"]

    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, oid)
        assert obj is not None
        assert obj.condition == "Poor"
        assert obj.needs_conservation is True
        assert obj.condition_notes == "Active flaking along upper cornice."

        rep = db.execute(select(ConditionReport).where(ConditionReport.object_id == oid)).scalar_one()
        rep_id = rep.id
        assert rep.report_number == "CR-HC-2026-001-1"
        assert rep.status == "final"
        assert rep.reason == "Pre-treatment survey"
        saved_json = json.loads(rep.report_data_json or "{}")
        assert len(saved_json["p"]) == 4  # foreign image stripped; section-inline preserved!
        assert any(p["id"] == "p_sec_inline" and p["at"] == "s_custom" for p in saved_json["p"])
        ov = next(p for p in saved_json["p"] if p["id"] == "p_ov")
        assert ov["lay"] == "o"  # auto-upgraded to Overall + Details
        assert ov["ann"][0]["x"] == 1.0  # clamped
        assert ov["ann"][0]["y"] == 0.0  # clamped
        assert len(ov["ann"]) == 5

    # Edit view loads hydrated image URLs
    edit_html = client.get(f"/objects/{oid}/condition-reports/{rep_id}/edit").text
    assert "Pre-Treatment Condition Report" in edit_html
    hydrated = _extract_script_json(edit_html, "cr-initial-data")
    assert isinstance(hydrated, dict)
    assert any(p["preview_url"].endswith("/preview") for p in hydrated["p"])

    # Print / PDF view renders letterhead, accent color, SVG data, and report title
    print_resp = client.get(f"/objects/{oid}/condition-reports/{rep_id}/print")
    assert print_resp.status_code == 200
    assert "Harbor Conservation Studio" in print_resp.text
    assert "#1e5f52" in print_resp.text
    assert "Pre-Treatment Condition Report" in print_resp.text
    assert "Gilding loss at crest" in print_resp.text
    assert "Pigment Analysis" in print_resp.text

    # Surfaces automatically in both Condition & Documents tabs
    cond_html = client.get(f"/objects/{oid}?tab=condition").text
    assert f'id="cr-{rep_id}"' in cond_html
    assert "CR-HC-2026-001-1" in cond_html
    assert "Update condition summary" not in cond_html
    assert f"/objects/{oid}/condition-reports/{rep_id}/print" in cond_html

    docs_html = client.get(f"/objects/{oid}?tab=documents").text
    assert "CR-HC-2026-001-1" in docs_html
    assert "Pre-Treatment Condition Report" in docs_html
    assert f"/objects/{oid}/condition-reports/{rep_id}/print" in docs_html

    # Full-text search matches custom section text AND annotation legend note
    assert "HC-2026-001" in client.get("/?q=cinnabar").text
    assert "HC-2026-001" in client.get("/?q=Gilding+loss+at+crest").text

    # Delete report preserves underlying ObjectImage and ObjectDocument records
    del_r = client.post(f"/objects/{oid}/condition-reports/{rep_id}/delete", follow_redirects=False)
    assert del_r.status_code == 303
    with app_instance.state.session_factory() as db:
        assert db.get(ConditionReport, rep_id) is None
        imgs = db.execute(select(ObjectImage).where(ObjectImage.object_id == oid)).scalars().all()
        docs = db.execute(select(ObjectDocument).where(ObjectDocument.object_id == oid)).scalars().all()
        assert len(imgs) == 2
        assert len(docs) == 1
        assert docs[0].condition_report_id is None


def test_draft_does_not_overwrite_object_condition_and_viewer_permissions(
    client: TestClient,
    app_instance,
) -> None:
    _, oid = _setup_studio_and_object(client)

    # Save a draft marking condition "Poor" — object should stay "Good"!
    draft_data = _extract_script_json(
        client.get(f"/objects/{oid}/condition-reports/builder").text,
        "cr-initial-data",
    )
    assert isinstance(draft_data, dict)
    for s in draft_data["s"]:
        for b in s["b"]:
            if b.get("k") == "date":
                b["v"] = date.today().isoformat()
            elif b.get("k") == "sum":
                b["v"] = "Draft notes only."

    save_draft = client.post(
        f"/objects/{oid}/condition-reports/builder",
        data={
            "report_data_json": json.dumps(draft_data),
            "title": "Working Draft",
            "overall_condition": "Poor",
            "priority": "High",
            "next_check_date": "2027-01-15",
            "needs_conservation": "true",
            "status": "draft",
            "after_save": "draft",
        },
        follow_redirects=False,
    )
    assert save_draft.status_code == 303
    assert "/edit?msg=draft_saved" in save_draft.headers["location"]
    rep_id = int(save_draft.headers["location"].split("/condition-reports/")[1].split("/edit")[0])

    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, oid)
        assert obj is not None
        assert obj.condition == "Good"
        assert obj.needs_conservation is False

    # Draft does not appear in upcoming scheduled checks ICS
    ics = client.get("/condition-checks/export.ics").text
    assert f"cond-check-{rep_id}" not in ics

    # Viewer can view Print/PDF view, but cannot open builder/edit/upload/delete
    client.post(
        "/settings/users/create",
        data={
            "username": "viewer1",
            "display_name": "Read Only Viewer",
            "password": "viewer-password-123",
            "role": "viewer",
        },
    )
    client.post("/logout")
    client.post("/login", data={"username": "viewer1", "password": "viewer-password-123"})

    assert client.get(f"/objects/{oid}/condition-reports/{rep_id}/print").status_code == 200
    assert client.get(f"/objects/{oid}/condition-reports/builder").status_code == 403
    assert client.get(f"/objects/{oid}/condition-reports/{rep_id}/edit").status_code == 403
    assert client.post(f"/objects/{oid}/condition-reports/{rep_id}/delete").status_code == 403
    assert (
        client.post(
            f"/objects/{oid}/condition-reports/upload-photo",
            files=[("file", ("x.png", _make_png_bytes(), "image/png"))],
        ).status_code
        == 403
    )
