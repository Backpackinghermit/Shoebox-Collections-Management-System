"""Phase 4 tests: Treatment Proposal & Authorization + Final Treatment Report tools."""

from __future__ import annotations

import io
import json
import re

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from app.models import (
    CollectionObject,
    ImportJob,
    ImportJobRow,
    ObjectDocument,
    ObjectImage,
    TreatmentRecord,
)
from app.services.import_service import find_objects_edited_since_import


def _make_png_bytes(width: int = 400, height: int = 300, color: tuple[int, int, int] = (70, 120, 100)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _extract_script_json(html: str, elem_id: str) -> dict | list:
    pattern = rf'<script[^>]*id="{re.escape(elem_id)}"[^>]*>(.*?)</script>'
    m = re.search(pattern, html, flags=re.DOTALL)
    assert m is not None, f"Missing JSON script tag #{elem_id}"
    return json.loads(m.group(1))


def _setup_studio_and_object(client: TestClient) -> tuple[int, int, int]:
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
            "default_proposal_terms": "Custom studio treatment authorization clause.",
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
            "accession_number": "HC-2026-201",
            "client_id": str(cid),
            "client_reference": "EHS-305",
            "title": "Portrait of a Sea Captain",
            "maker": "Unknown 19th-c. painter",
            "date_display": "1854",
            "medium": "Oil on canvas",
            "dimensions": "76 x 61 cm",
            "condition": "Poor",
            "status": "Intake / Pending",
        },
        follow_redirects=False,
    )
    assert obj_r.status_code == 303
    oid = int(obj_r.headers["location"].split("/objects/")[1].split("?")[0])

    # Baseline Condition Report
    cr_r = client.post(
        f"/objects/{oid}/condition-reports/new",
        data={
            "overall_condition": "Poor",
            "summary_notes": "Yellowed varnish and edge tear.",
            "needs_conservation": "true",
        },
        follow_redirects=False,
    )
    assert cr_r.status_code == 303
    cond_html = client.get(f"/objects/{oid}?tab=condition").text
    cr_id = int(re.search(r'id="cr-(\d+)"', cond_html).group(1))  # type: ignore[union-attr]
    return cid, oid, cr_id


def test_full_treatment_proposal_approval_to_final_report_workflow(
    client: TestClient,
    app_instance,
) -> None:
    _, oid, cr_id = _setup_studio_and_object(client)

    # 1. Proposal builder pre-populates Studio Profile, custom proposal clause, Client, Object, and CR
    prop_html = client.get(f"/objects/{oid}/treatments/new?type=proposal").text
    assert "TP-HC-2026-201-1" in prop_html
    assert "Custom studio treatment authorization clause." in prop_html
    assert 'id="cr-photo-picker-modal"' in prop_html
    assert 'id="cr-open-general-picker"' in prop_html
    assert 'id="cr-dz"' not in prop_html
    assert 'id="cr-obj-picker"' not in prop_html
    assert "+ Photo" in prop_html
    prop_data = _extract_script_json(prop_html, "tr-initial-data")
    assert isinstance(prop_data, dict)
    assert prop_data["include_signatures"] is True
    assert prop_data["condition_report_id"] == cr_id

    for s in prop_data["s"]:
        for b in s["b"]:
            if b.get("k") == "timeline":
                b["v"] = "4–6 weeks"
            elif b.get("k") == "fee":
                b["v"] = "$2,400 estimate"
            elif b.get("k") == "steps":
                b["v"] = "1. Surface clean\n2. Mend edge tear with BEVA\n3. Varnish with Regalrez"
            elif b.get("k") == "mat_prop":
                b["v"] = "Paraloid B-72, Regalrez 1094, Japanese kozo paper"

    save_tp = client.post(
        f"/objects/{oid}/treatments/new",
        data={
            "record_type": "proposal",
            "record_data_json": json.dumps(prop_data),
            "title": "Treatment Proposal & Authorization",
            "status": "final",
            "after_save": "finish",
            "authorization_status": "pending",
            "condition_report_id": str(cr_id),
            "include_signatures": "true",
            "terms_text": "Custom studio treatment authorization clause.",
            "client_printed_name": "Marcus Hale",
            "conservator_printed_name": "Elena Conservator",
            "sync_object_status": "true",
        },
        files={"attachment": ("estimate_sheet.txt", b"Line item breakdown", "text/plain")},
        follow_redirects=False,
    )
    assert save_tp.status_code == 303
    assert save_tp.headers["location"] == f"/objects/{oid}?tab=treatment&msg=treatment_saved"

    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, oid)
        assert obj is not None
        assert obj.status == "Proposal sent"
        tp = db.execute(select(TreatmentRecord).where(TreatmentRecord.object_id == oid)).scalar_one()
        tp_id = tp.id
        assert tp.record_number == "TP-HC-2026-201-1"
        assert tp.fee_estimate == "$2,400 estimate"
        assert tp.authorization_status == "pending"

    # Print view renders proposal authorization clause and signatures
    tp_print = client.get(f"/objects/{oid}/treatments/{tp_id}/print").text
    assert "Harbor Conservation Studio" in tp_print
    assert "Custom studio treatment authorization clause." in tp_print
    assert "Marcus Hale" in tp_print
    assert "Authorization" in tp_print

    # 2. One-click Approve advances proposal to Approved and object to 'In treatment'
    app_r = client.post(
        f"/objects/{oid}/treatments/{tp_id}/approve",
        data={"approved_by": "Marcus Hale"},
        follow_redirects=False,
    )
    assert app_r.status_code == 303
    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, oid)
        tp = db.get(TreatmentRecord, tp_id)
        assert obj is not None and obj.status == "In treatment"
        assert tp is not None and tp.authorization_status == "approved"
        assert tp.approved_by == "Marcus Hale"
        assert tp.approved_date is not None

    # 3. Create Final Treatment Report from approved proposal (pre-fills steps & materials!)
    rep_html = client.get(f"/objects/{oid}/treatments/new?type=report&from_proposal={tp_id}").text
    rep_data = _extract_script_json(rep_html, "tr-initial-data")
    assert isinstance(rep_data, dict)
    assert rep_data["source_proposal_id"] == tp_id
    by_key = {b["k"]: b["v"] for s in rep_data["s"] for b in s["b"] if b.get("k")}
    assert "BEVA" in by_key["performed"]
    assert "Paraloid B-72" in by_key["materials_used"]
    assert "TP-HC-2026-201-1" in by_key["tp_ref"]

    # Upload 2 before/after photos straight to disk via /treatments/upload-photo
    up = client.post(
        f"/objects/{oid}/treatments/upload-photo",
        files=[
            ("file", ("before.png", _make_png_bytes(500, 400, (120, 100, 60)), "image/png")),
            ("file", ("after.png", _make_png_bytes(500, 400, (180, 175, 165)), "image/png")),
        ],
    )
    assert up.status_code == 200
    imgs = up.json()["uploaded"]
    assert len(imgs) == 2

    rep_data["p"] = [
        {
            "id": "p_bef",
            "image_id": imgs[0]["image_id"],
            "cap": "Before treatment overall",
            "lay": "g",  # Auto-upgrades to 'o' because of linked detail
            "at": None,
            "ann": [
                {
                    "id": "a1",
                    "type": "pin",
                    "label": "A",
                    "color": "#d93025",
                    "note": "Tear consolidated with kozo",
                    "detailId": "p_aft",
                    "x": 1.5,
                    "y": 0.4,
                }
            ],
        },
        {
            "id": "p_aft",
            "image_id": imgs[1]["image_id"],
            "cap": "After varnish removal and tear repair",
            "lay": "g",
            "at": None,
            "ann": [],
        },
        {
            "id": "p_sec_inline",
            "image_id": imgs[1]["image_id"],
            "cap": "Section inline after treatment photo",
            "lay": "g",
            "at": rep_data["s"][-1]["id"],
            "ann": [],
        },
    ]

    # Save as DRAFT first: must NOT change status or clear needs_conservation
    draft_r = client.post(
        f"/objects/{oid}/treatments/new",
        data={
            "record_type": "report",
            "record_data_json": json.dumps(rep_data),
            "title": "Final Treatment Report",
            "status": "draft",
            "after_save": "draft",
            "source_proposal_id": str(tp_id),
            "post_treatment_condition": "Good",
            "update_object_condition": "true",
            "mark_ready_for_pickup": "true",
        },
        follow_redirects=False,
    )
    assert draft_r.status_code == 303
    tr_id = int(re.search(r"/treatments/(\d+)/edit", draft_r.headers["location"]).group(1))  # type: ignore[union-attr]
    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, oid)
        assert obj is not None
        assert obj.status == "In treatment"
        assert obj.condition == "Poor"
        assert obj.needs_conservation is True

    # Finalize Final Treatment Report -> Ready for pickup + Good + clears needs_conservation
    fin_r = client.post(
        f"/objects/{oid}/treatments/{tr_id}/edit",
        data={
            "record_type": "report",
            "record_data_json": json.dumps(rep_data),
            "title": "Final Treatment Report",
            "status": "final",
            "after_save": "print",
            "condition_report_id": str(cr_id),
            "source_proposal_id": str(tp_id),
            "post_treatment_condition": "Good",
            "update_object_condition": "true",
            "mark_ready_for_pickup": "true",
        },
        follow_redirects=False,
    )
    assert fin_r.status_code == 303
    assert fin_r.headers["location"] == f"/objects/{oid}/treatments/{tr_id}/print"

    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, oid)
        tr = db.get(TreatmentRecord, tr_id)
        assert obj is not None and obj.status == "Ready for pickup"
        assert obj.condition == "Good"
        assert obj.needs_conservation is False
        assert tr is not None
        saved = json.loads(tr.record_data_json or "{}")
        assert saved["p"][0]["lay"] == "o"
        assert saved["p"][0]["ann"][0]["x"] == 1.0  # clamped
        assert any(p["id"] == "p_sec_inline" and p["at"] == rep_data["s"][-1]["id"] for p in saved["p"])

    # Print view, Treatment tab, Documents tab, and full-text search
    tr_print = client.get(f"/objects/{oid}/treatments/{tr_id}/print").text
    assert "Tear consolidated with kozo" in tr_print
    assert "Paraloid B-72" in tr_print

    docs_html = client.get(f"/objects/{oid}?tab=documents").text
    assert "TP-HC-2026-201-1" in docs_html
    assert "TR-HC-2026-201-1" in docs_html
    assert "HC-2026-201" in client.get("/?q=Paraloid+B-72").text
    assert "HC-2026-201" in client.get("/?q=Tear+consolidated+with+kozo").text

    # Undo Import protection detects treatment records
    with app_instance.state.session_factory() as db:
        job = ImportJob(filename="imp.csv", mode="create_only", status="committed", created_count=1)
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
        assert any(o.id == oid for o in find_objects_edited_since_import(db, job.id))

    # Viewer permissions: print=200, builder/edit/approve/upload/delete=403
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

    assert client.get(f"/objects/{oid}/treatments/{tr_id}/print").status_code == 200
    assert client.get(f"/objects/{oid}/treatments/new?type=proposal").status_code == 403
    assert client.get(f"/objects/{oid}/treatments/{tr_id}/edit").status_code == 403
    assert client.post(f"/objects/{oid}/treatments/{tp_id}/approve").status_code == 403
    assert client.post(f"/objects/{oid}/treatments/{tr_id}/delete").status_code == 403
    assert (
        client.post(
            f"/objects/{oid}/treatments/upload-photo",
            files=[("file", ("v.png", _make_png_bytes(), "image/png"))],
        ).status_code
        == 403
    )

    # Safe deletes preserve images & documents and unlink cross-references
    client.post("/logout")
    client.post("/login", data={"username": "admin", "password": "admin-password-123"})
    assert client.post(f"/objects/{oid}/condition-reports/{cr_id}/delete", follow_redirects=False).status_code == 303
    assert client.post(f"/objects/{oid}/treatments/{tp_id}/delete", follow_redirects=False).status_code == 303
    with app_instance.state.session_factory() as db:
        tr = db.get(TreatmentRecord, tr_id)
        assert tr is not None
        assert tr.condition_report_id is None
        assert tr.source_proposal_id is None
        assert len(db.execute(select(ObjectImage).where(ObjectImage.object_id == oid)).scalars().all()) == 2
        docs = db.execute(select(ObjectDocument).where(ObjectDocument.object_id == oid)).scalars().all()
        assert len(docs) == 1
        assert docs[0].treatment_record_id is None
