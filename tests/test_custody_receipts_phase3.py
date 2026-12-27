"""Phase 3 tests: Drop-Off / Intake & Return / Pick-Up Custody Receipts."""

from __future__ import annotations

import json
import re
from datetime import date

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import CollectionObject, ConditionReport, CustodyReceipt, ImportJob, ImportJobRow, ObjectDocument
from app.services.import_service import find_objects_edited_since_import


def _setup_studio_and_object(client: TestClient) -> tuple[int, int]:
    r = client.post(
        "/setup",
        data={
            "institution_name": "Harbor Conservation Studio",
            "studio_address": "123 Wharf Way, Salem, MA",
            "studio_phone": "555-0199",
            "studio_email": "studio@harbor.example",
            "studio_website": "harbor.example",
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
            "default_dropoff_terms": "Custom studio drop-off acknowledgment text.",
            "default_return_terms": "Custom studio return acknowledgment text.",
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
            "accession_number": "HC-2026-101",
            "client_id": str(cid),
            "client_reference": "EHS-204",
            "title": "Carved Ship Figurehead",
            "maker": "Unknown carver",
            "date_display": "c. 1845",
            "medium": "Polychrome pine",
            "dimensions": "110 x 35 x 42 cm",
            "condition": "Fair",
            "status": "In treatment",
        },
        follow_redirects=False,
    )
    assert obj_r.status_code == 303
    oid = int(obj_r.headers["location"].split("/objects/")[1].split("?")[0])
    return cid, oid


def test_dropoff_receipt_prepopulation_intake_date_sync_attachment_and_print(
    client: TestClient,
    app_instance,
) -> None:
    _, oid = _setup_studio_and_object(client)

    # Pre-populated builder form (supports both ?type=dropoff and ?type=intake alias)
    new_html = client.get(f"/objects/{oid}/receipts/new?type=intake").text
    assert "IN-HC-2026-101-1" in new_html
    assert "Object Intake Receipt" in new_html
    assert "Harbor Conservation Studio" in new_html
    assert "Custom studio drop-off acknowledgment text." in new_html
    assert "Essex Historical Society" in new_html
    assert "Marcus Hale" in new_html
    assert "Carved Ship Figurehead" in new_html
    assert "EHS-204" in new_html
    assert "Also received" in new_html

    # Save finalized Intake receipt with set_intake_date=true and signed scan attachment
    save_r = client.post(
        f"/objects/{oid}/receipts/new",
        data={
            "receipt_type": "dropoff",
            "receipt_number": "IN-HC-2026-101-1",
            "title": "Object Intake Receipt",
            "status": "final",
            "after_save": "finish",
            "receipt_date": "2026-12-20",
            "receipt_time": "10:15 AM",
            "location_text": "123 Wharf Way, Salem, MA",
            "accompanying_items": "Custom birchwood travel crate and foam wedges",
            "terms_text": "Custom studio drop-off acknowledgment text.",
            "exceptions_notes": "",
            "client_printed_name": "Marcus Hale",
            "client_title": "Curator",
            "conservator_printed_name": "Elena Conservator",
            "conservator_title": "Principal Conservator",
            "lh_0": "Harbor Conservation Studio",
            "lh_1": "123 Wharf Way, Salem, MA",
            "lh_2": "555-0199",
            "lh_3": "studio@harbor.example",
            "lh_4": "harbor.example",
            "accent_color": "#1e5f52",
            "client_name": "Essex Historical Society",
            "contact_person": "Marcus Hale",
            "client_email": "mhale@essex.example",
            "client_phone": "555-0142",
            "accession_number": "HC-2026-101",
            "client_reference": "EHS-204",
            "object_title": "Carved Ship Figurehead",
            "maker": "Unknown carver",
            "period": "c. 1845",
            "materials": "Polychrome pine",
            "dimensions": "110 x 35 x 42 cm",
            "set_intake_date": "true",
        },
        files={"attachment": ("signed_intake.pdf", b"%PDF-1.4 mock signed scan", "application/pdf")},
        follow_redirects=False,
    )
    assert save_r.status_code == 303
    assert save_r.headers["location"] == f"/objects/{oid}?tab=custody&msg=receipt_saved"

    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, oid)
        assert obj is not None
        assert obj.accession_date == date(2026, 12, 20)
        rec = db.execute(select(CustodyReceipt).where(CustodyReceipt.object_id == oid)).scalar_one()
        rec_id = rec.id
        doc = db.execute(select(ObjectDocument).where(ObjectDocument.object_id == oid)).scalar_one()
        assert doc.custody_receipt_id == rec_id
        assert doc.doc_type == "Intake receipt"

    # Print / PDF view renders blank ruled handwriting lines when exceptions_notes is blank
    print_resp = client.get(f"/objects/{oid}/receipts/{rec_id}/print")
    assert print_resp.status_code == 200
    assert "Harbor Conservation Studio" in print_resp.text
    assert "#1e5f52" in print_resp.text
    assert "IN-HC-2026-101-1" in print_resp.text
    assert "Exceptions or notes at intake" in print_resp.text
    assert "Custom birchwood travel crate and foam wedges" in print_resp.text
    assert print_resp.text.count('<div class="rule"></div>') == 3

    # Surfaces on both Intake & Return tab and Documents tab
    cust_html = client.get(f"/objects/{oid}?tab=custody").text
    assert f'id="rec-{rec_id}"' in cust_html
    assert "signed_intake" in cust_html or "IN-HC-2026-101-1" in cust_html
    assert "+ New intake receipt" in cust_html

    docs_html = client.get(f"/objects/{oid}?tab=documents").text
    assert "IN-HC-2026-101-1" in docs_html
    assert "Intake receipt" in docs_html
    assert f"/objects/{oid}/receipts/{rec_id}/print" in docs_html
    assert "Receipt:" in docs_html

    # Full-text search matches receipt number and accompanying crate notes
    assert "HC-2026-101" in client.get("/?q=birchwood+travel+crate").text
    assert "HC-2026-101" in client.get("/?q=IN-HC-2026-101-1").text


def test_return_receipt_links_cr_completes_object_protects_undo_and_enforces_viewer_permissions(
    client: TestClient,
    app_instance,
) -> None:
    _, oid = _setup_studio_and_object(client)

    # Create a ConditionReport to link
    cr_data = {
        "lh": ["Harbor Conservation Studio", "", "", "", ""],
        "ac": "#1e5f52",
        "s": [
            {
                "id": "s1",
                "t": "Details",
                "pb": False,
                "b": [
                    {"id": "b1", "k": "num", "l": "Report Number", "t": "line", "v": "CR-FIG-2026-1"},
                    {"id": "b2", "k": "date", "l": "Date", "t": "date", "v": "2026-12-22"},
                ],
            },
            {
                "id": "s2",
                "t": "Condition",
                "pb": False,
                "b": [
                    {"id": "b3", "k": "sum", "l": "Summary", "t": "area", "v": "Consolidated and stable."},
                ],
            },
        ],
        "p": [],
    }
    cr_post = client.post(
        f"/objects/{oid}/condition-reports/builder",
        data={
            "report_data_json": json.dumps(cr_data),
            "title": "Post-Treatment Condition Report",
            "overall_condition": "Good",
            "priority": "Low",
            "status": "final",
            "after_save": "finish",
        },
        follow_redirects=False,
    )
    assert cr_post.status_code == 303
    with app_instance.state.session_factory() as db:
        cr = db.execute(select(ConditionReport).where(ConditionReport.object_id == oid)).scalar_one()
        cr_id = cr.id

    ret_html = client.get(f"/objects/{oid}/receipts/new?type=return").text
    assert "RET-HC-2026-101-1" in ret_html
    assert "Custom studio return acknowledgment text." in ret_html
    assert "Also returned" in ret_html
    assert "CR-FIG-2026-1" in ret_html

    # 1. Saving as DRAFT does NOT mark object Completed / Returned
    draft_r = client.post(
        f"/objects/{oid}/receipts/new",
        data={
            "receipt_type": "return",
            "receipt_number": "RET-HC-2026-101-1",
            "title": "Object Return Receipt",
            "status": "draft",
            "after_save": "draft",
            "receipt_date": "2026-12-26",
            "condition_report_id": str(cr_id),
            "mark_completed": "true",
            "exceptions_notes": "Minor frame nick noted at pick-up.",
        },
        follow_redirects=False,
    )
    assert draft_r.status_code == 303
    assert "/edit?msg=draft_saved" in draft_r.headers["location"]
    rec_id = int(re.search(r"/receipts/(\d+)/edit", draft_r.headers["location"]).group(1))  # type: ignore[union-attr]

    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, oid)
        assert obj is not None
        assert obj.status == "In treatment"

    # 2. Finalizing Return Receipt with mark_completed=true moves object to /completed!
    fin_r = client.post(
        f"/objects/{oid}/receipts/{rec_id}/edit",
        data={
            "receipt_type": "return",
            "receipt_number": "RET-HC-2026-101-1",
            "title": "Object Return Receipt",
            "status": "final",
            "after_save": "print",
            "receipt_date": "2026-12-26",
            "condition_report_id": str(cr_id),
            "mark_completed": "true",
            "exceptions_notes": "Minor frame nick noted at pick-up.",
            "terms_text": "Custom studio return acknowledgment text.",
        },
        follow_redirects=False,
    )
    assert fin_r.status_code == 303
    assert fin_r.headers["location"] == f"/objects/{oid}/receipts/{rec_id}/print"

    print_html = client.get(f"/objects/{oid}/receipts/{rec_id}/print").text
    assert "Minor frame nick noted at pick-up." in print_html
    assert "CR-FIG-2026-1" in print_html
    assert '<div class="rule"></div>' not in print_html

    assert "HC-2026-101" not in client.get("/").text
    assert "HC-2026-101" in client.get("/completed").text

    # 3. Deleting the linked ConditionReport unlinks condition_report_id safely without deleting the receipt
    assert client.post(f"/objects/{oid}/condition-reports/{cr_id}/delete", follow_redirects=False).status_code == 303
    with app_instance.state.session_factory() as db:
        rec = db.get(CustodyReceipt, rec_id)
        assert rec is not None
        assert rec.condition_report_id is None

    # 4. Undo Import guard detects objects with custody receipts added afterwards
    with app_instance.state.session_factory() as db:
        job = ImportJob(filename="test.csv", mode="create_only", status="committed", created_count=1)
        db.add(job)
        db.flush()
        db.add(
            ImportJobRow(
                job_id=job.id,
                object_id=oid,
                operation="created",
                previous_state_json=json.dumps({"post_version": db.get(CollectionObject, oid).version}),  # type: ignore[union-attr]
            )
        )
        db.commit()
        edited = find_objects_edited_since_import(db, job.id)
        assert any(o.id == oid for o in edited)

    # 5. Viewer can open /print but cannot create/edit/delete receipts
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

    assert client.get(f"/objects/{oid}/receipts/{rec_id}/print").status_code == 200
    assert client.get(f"/objects/{oid}/receipts/new?type=dropoff").status_code == 403
    assert client.get(f"/objects/{oid}/receipts/{rec_id}/edit").status_code == 403
    assert client.post(f"/objects/{oid}/receipts/{rec_id}/delete").status_code == 403

    # 6. Deleting receipt (as admin) keeps any linked ObjectDocument files safe
    client.post("/logout")
    client.post("/login", data={"username": "admin", "password": "admin-password-123"})
    client.post(
        f"/objects/{oid}/documents",
        data={"title": "Signed Return Copy", "doc_type": "Return receipt", "custody_receipt_id": str(rec_id)},
        files={"file": ("ret_signed.txt", b"Signed copy", "text/plain")},
    )
    assert client.post(f"/objects/{oid}/receipts/{rec_id}/delete", follow_redirects=False).status_code == 303
    with app_instance.state.session_factory() as db:
        assert db.get(CustodyReceipt, rec_id) is None
        doc = db.execute(select(ObjectDocument).where(ObjectDocument.object_id == oid)).scalar_one()
        assert doc.title == "Signed Return Copy"
        assert doc.custody_receipt_id is None
