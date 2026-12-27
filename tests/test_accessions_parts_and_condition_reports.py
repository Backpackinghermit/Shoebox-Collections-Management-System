"""Tests for Object Parts and always-on Condition History & Checks."""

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
        data={"accession_number": acc, "title": title, "status": "Intake / Pending"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    return int(resp.headers["location"].split("/objects/")[1].split("?")[0])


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

    # Always enabled on conservator edition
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


def test_condition_report_attachments_and_doc_limit_streaming(
    client: TestClient, app_instance, monkeypatch
) -> None:
    import io
    from app.models import ConditionReport, ObjectDocument
    from app.services import media_service

    # Default limit raised to 250 MB
    assert media_service.MAX_DOC_BYTES == 250 * 1024 * 1024

    _bootstrap(client)
    oid = _create_obj(client, "2026.88", "Parchment Map")

    today_iso = date.today().isoformat()
    pdf_bytes = b"%PDF-1.4\n%condition report scan\n" * 20

    # 1. Log a condition report WITH an attached PDF
    resp = client.post(
        f"/objects/{oid}/condition-reports/new",
        data={
            "checked_date": today_iso,
            "overall_condition": "Fair",
            "examiner": "Alex Conservator",
            "summary_notes": "Small tear along fold.",
            "attachment_title": "2026 Fold Inspection PDF",
        },
        files={"attachment": ("inspection.pdf", io.BytesIO(pdf_bytes), "application/pdf")},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "msg=saved" in resp.headers["location"]

    with app_instance.state.session_factory() as db:
        rep = db.execute(
            select(ConditionReport).where(ConditionReport.object_id == oid)
        ).scalar_one()
        doc = db.execute(
            select(ObjectDocument).where(ObjectDocument.object_id == oid)
        ).scalar_one()
        assert doc.condition_report_id == rep.id
        assert doc.doc_type == "Condition report"
        assert doc.title == "2026 Fold Inspection PDF"
        rep_id, doc1_id = rep.id, doc.id

    # 2. Attachment appears in BOTH Condition tab AND Documents tab with link
    cond_html = client.get(f"/objects/{oid}?tab=condition").text
    assert f'id="cr-{rep_id}"' in cond_html
    assert "2026 Fold Inspection PDF" in cond_html

    docs_html = client.get(f"/objects/{oid}?tab=documents").text
    assert "2026 Fold Inspection PDF" in docs_html
    assert f"/objects/{oid}?tab=condition#cr-{rep_id}" in docs_html
    assert f"{today_iso} (Fair)" in docs_html

    # 3. Upload a second document from the Documents tab linked to the same condition report
    r_doc2 = client.post(
        f"/objects/{oid}/documents",
        data={
            "title": "Microscope Photo Notes",
            "doc_type": "Condition report",
            "condition_report_id": str(rep_id),
        },
        files={"file": ("notes.pdf", io.BytesIO(b"%PDF-1.4\nnotes"), "application/pdf")},
        follow_redirects=False,
    )
    assert r_doc2.status_code == 303
    assert "msg=doc_added" in r_doc2.headers["location"]

    cond_html2 = client.get(f"/objects/{oid}?tab=condition").text
    assert "Microscope Photo Notes" in cond_html2

    # 4. Streaming upload enforces MAX_DOC_BYTES and leaves no orphan temp/doc file
    monkeypatch.setattr(media_service, "MAX_DOC_BYTES", 1024)
    docs_dir = app_instance.state.config.docs_dir
    before_files = set(docs_dir.iterdir())

    too_big = b"X" * 2048
    r_big_doc = client.post(
        f"/objects/{oid}/documents",
        data={"title": "Too Big", "doc_type": "Other"},
        files={"file": ("huge.pdf", io.BytesIO(too_big), "application/pdf")},
        follow_redirects=False,
    )
    assert r_big_doc.status_code == 303
    assert "err=" in r_big_doc.headers["location"]
    assert "1+MB" in r_big_doc.headers["location"] or "exceeds" in r_big_doc.headers["location"]
    assert set(docs_dir.iterdir()) == before_files

    # Oversized attachment on a new condition report rolls back the report too
    r_big_cr = client.post(
        f"/objects/{oid}/condition-reports/new",
        data={"checked_date": today_iso, "overall_condition": "Poor"},
        files={"attachment": ("huge_cr.pdf", io.BytesIO(too_big), "application/pdf")},
        follow_redirects=False,
    )
    assert r_big_cr.status_code == 303
    assert "err=" in r_big_cr.headers["location"]
    assert set(docs_dir.iterdir()) == before_files
    with app_instance.state.session_factory() as db:
        assert len(list(db.execute(select(ConditionReport)).scalars().all())) == 1

    assert rep_id > 0 and doc1_id > 0
