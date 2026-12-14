"""Phase 3 tests: General Lists & Saved Views, Exhibitions, Unified Loans, Module Toggle Invariants, and Recent."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import (
    CollectionObject,
    ExhibitionObject,
    FeatureFlag,
    LoanDocument,
    User,
)
from app.security import hash_password


def _setup_app_with_sample_objects(client: TestClient, app_instance) -> tuple[int, int, int]:
    """Initialize app with Exhibitions ON, Loans ON, 2 users, and 3 sample objects."""
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Oakridge Historical Society",
            "admin_username": "admin",
            "admin_display_name": "Ada Registrar",
            "admin_password": "admin-password-123",
            "enable_exhibitions": "true",
            "enable_loans": "true",
            "backup_frequency": "daily",
        },
    )
    assert resp.status_code == 303

    with app_instance.state.session_factory() as db:
        db.add(
            User(
                username="volunteer",
                display_name="Sam Volunteer",
                password_hash=hash_password("volunteer-password-123"),
                role="user",
                is_active=True,
            )
        )
        db.commit()

    oids: list[int] = []
    samples = [
        ("1987.014.003", "Wedding Ring Quilt", "Cotton, indigo dye", "On view"),
        ("1992.022.001", "Woven Coverlet", "Wool and indigo linen", "In storage"),
        ("2005.003.008", "Surveyor Compass", "Brass and glass", "On loan"),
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
    assert client.get(f"/objects/{oid2}").status_code == 200  # still exists in catalog!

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

    # Volunteer user starts with an empty Recent history until they view an object
    with TestClient(app_instance, follow_redirects=False) as vol_client:
        vol_client.post("/login", data={"username": "volunteer", "password": "volunteer-password-123"})
        vol_recent_empty = vol_client.get("/recent")
        assert "You haven’t created or edited any objects yet." in vol_recent_empty.text
        vol_client.get(f"/objects/{oid1}")
        vol_recent_after = vol_client.get("/recent")
        assert "Wedding Ring Quilt" in vol_recent_after.text


def test_exhibitions_crud_start_with_checklist_reorder_and_locking(
    client: TestClient, app_instance
) -> None:
    oid1, oid2, oid3 = _setup_app_with_sample_objects(client, app_instance)

    # Empty state when 0 exhibitions exist
    empty_exh = client.get("/exhibitions")
    assert empty_exh.status_code == 200
    assert "No exhibitions yet" in empty_exh.text

    # Create exhibition using "Start with: search" for "indigo" (matches oid1 & oid2)
    create_resp = client.post(
        "/exhibitions/new",
        data={
            "name": "Fall Exhibition 2027",
            "venue": "Gallery 2",
            "curator": "Dr. Vance",
            "opens_on": "2027-10-02",
            "closes_on": "2028-01-09",
            "start_with": "search",
            "search_q": "indigo",
            "search_scope": "all",
        },
    )
    assert create_resp.status_code == 303
    exh_id = int(create_resp.headers["location"].split("id=")[1].split("&")[0])

    page = client.get(f"/exhibitions?id={exh_id}")
    assert page.status_code == 200
    assert "Fall Exhibition 2027" in page.text
    assert "2 objects in this exhibition" in page.text
    assert f'href="/objects/{oid1}"' in page.text
    assert f'href="/objects/{oid2}"' in page.text
    assert f'href="/objects/{oid3}"' not in page.text

    # Add oid3 via universal "Add to list" endpoint using target_ref="exhibitions:<id>"
    universal_add = client.post(
        "/objects/lists/add",
        data={"object_ids": str(oid3), "target_ref": f"exhibitions:{exh_id}", "return_to": "/"},
    )
    assert universal_add.status_code == 303
    assert universal_add.headers["location"] == f"/exhibitions?id={exh_id}"

    with app_instance.state.session_factory() as db:
        items = list(
            db.execute(
                select(ExhibitionObject)
                .where(ExhibitionObject.exhibition_id == exh_id)
                .order_by(ExhibitionObject.sort_order.asc())
            ).scalars().all()
        )
        assert len(items) == 3
        first_item_id, second_item_id, third_item_id = items[0].id, items[1].id, items[2].id

    # Update Case / position, Mount, Prep status, and Notes on first item
    upd_item = client.post(
        f"/exhibitions/{exh_id}/items/{first_item_id}/update",
        data={
            "case_position": "Case 1",
            "mount_type": "Flat mount",
            "prep_status": "done",
            "notes": "Acid-free backing ready",
        },
    )
    assert upd_item.status_code == 303

    # Drag-and-drop reorder endpoint reverses order
    reorder_resp = client.post(
        f"/exhibitions/{exh_id}/reorder",
        data={"ordered_ids": f"{third_item_id},{first_item_id},{second_item_id}"},
        headers={"HX-Request": "true"},
    )
    assert reorder_resp.status_code == 204

    checklist_page = client.get(f"/exhibitions/{exh_id}/checklist")
    assert checklist_page.status_code == 200
    assert "Case 1 / Flat mount" in checklist_page.text
    assert checklist_page.text.index("Surveyor Compass") < checklist_page.text.index("Wedding Ring Quilt")

    # Optimistic locking on exhibition details: first edit bumps version 1 -> 2
    assert client.post(
        f"/exhibitions/{exh_id}/edit",
        data={
            "version": "1",
            "name": "Fall Exhibition 2027",
            "venue": "Main Gallery",
            "curator": "Dr. Vance",
            "opens_on": "2027-10-02",
            "closes_on": "2028-01-09",
            "status": "current",
        },
    ).status_code == 303

    # Stale version=1 edit must be blocked with 409 Conflict
    stale = client.post(
        f"/exhibitions/{exh_id}/edit",
        data={
            "version": "1",
            "name": "Stale Overwrite Attempt",
            "venue": "Old Venue",
            "status": "planned",
        },
    )
    assert stale.status_code == 409
    assert "Concurrent edit conflict" in stale.text
    assert "Stale Overwrite Attempt" in stale.text


def test_unified_loans_incoming_outgoing_overdue_documents_locking_and_module_toggles(
    client: TestClient, app_instance
) -> None:
    oid1, oid2, oid3 = _setup_app_with_sample_objects(client, app_instance)

    # Empty state when 0 loans exist
    empty_loans = client.get("/loans")
    assert empty_loans.status_code == 200
    assert "No loans recorded yet" in empty_loans.text

    # Create an Outgoing past-due active loan -> should automatically appear in Overdue bucket
    yesterday = (date.today() - timedelta(days=5)).isoformat()
    last_month = (date.today() - timedelta(days=35)).isoformat()
    out_resp = client.post(
        "/loans/new",
        data={
            "loan_number": "L-2026-011",
            "direction": "outgoing",
            "counterparty_name": "Valley County Museum",
            "contact_details": "registrar@valleymuseum.org",
            "start_date": last_month,
            "end_date": yesterday,
            "status": "active",
            "next_step": "Return shipment needed",
            "start_with": "selected",
            "selected_ids": str(oid3),
        },
    )
    assert out_resp.status_code == 303
    out_loan_id = int(out_resp.headers["location"].split("/loans/")[1].split("?")[0])

    # Create an Incoming pending loan
    in_resp = client.post(
        "/loans/new",
        data={
            "loan_number": "IL-2026-002",
            "direction": "incoming",
            "counterparty_name": "State Archives",
            "status": "requested",
            "next_step": "Countersign agreement",
            "start_with": "selected",
            "selected_ids": str(oid1),
        },
    )
    assert in_resp.status_code == 303
    in_loan_id = int(in_resp.headers["location"].split("/loans/")[1].split("?")[0])

    # Sidebar bucket filtering distinguishes outgoing overdue vs incoming pending
    overdue_out = client.get("/loans?direction=outgoing&bucket=overdue")
    assert overdue_out.status_code == 200
    assert "L-2026-011" in overdue_out.text
    assert "IL-2026-002" not in overdue_out.text

    pending_in = client.get("/loans?direction=incoming&bucket=pending")
    assert pending_in.status_code == 200
    assert "IL-2026-002" in pending_in.text
    assert "L-2026-011" not in pending_in.text

    # Attach a loan agreement PDF on disk (zero DB blobs) and check printable agreement
    pdf_bytes = b"%PDF-1.4\n%%Loan Agreement\n%%EOF\n"
    doc_resp = client.post(
        f"/loans/{out_loan_id}/documents",
        data={"title": "Signed Outgoing Agreement"},
        files={"file": ("loan_L_2026_011.pdf", pdf_bytes, "application/pdf")},
    )
    assert doc_resp.status_code == 303

    with app_instance.state.session_factory() as db:
        ldoc = db.execute(select(LoanDocument).where(LoanDocument.loan_id == out_loan_id)).scalar_one()
        ldoc_path: Path = app_instance.state.config.media_dir / ldoc.file_path
        assert ldoc_path.is_file()

    agreement_page = client.get(f"/loans/{out_loan_id}/agreement")
    assert agreement_page.status_code == 200
    assert "Outgoing Loan Agreement" in agreement_page.text
    assert "Surveyor Compass" in agreement_page.text
    assert "Valley County Museum" in agreement_page.text

    # Optimistic locking on Loan edit: first edit succeeds, stale version=1 returns 409
    assert client.post(
        f"/loans/{in_loan_id}/edit",
        data={
            "version": "1",
            "loan_number": "IL-2026-002",
            "direction": "incoming",
            "counterparty_name": "State Archives",
            "status": "approved",
            "next_step": "Schedule courier",
        },
    ).status_code == 303

    stale_loan = client.post(
        f"/loans/{in_loan_id}/edit",
        data={
            "version": "1",
            "loan_number": "IL-2026-002",
            "direction": "incoming",
            "counterparty_name": "Stale Lender Name",
            "status": "requested",
        },
    )
    assert stale_loan.status_code == 409
    assert "Concurrent edit conflict" in stale_loan.text

    # MODULE TOGGLE INVARIANTS:
    # While Loans is ON, oid3's Object Page shows Loans sub-tab and loan chip, and search matches "Valley County Museum"
    obj3_on = client.get(f"/objects/{oid3}")
    assert "L-2026-011" in obj3_on.text
    assert f'/objects/{oid3}?tab=loans' in obj3_on.text
    assert "Surveyor Compass" in client.get("/?q=Valley+County").text

    # Toggle Loans OFF -> hides tab, redirects /loans, hides object sub-tab/chip, excludes from search,
    # while "On loan" status value on oid3 survives untouched (Rule 5) and DB records stay intact!
    with app_instance.state.session_factory() as db:
        flag = db.get(FeatureFlag, "loans")
        assert flag is not None
        flag.enabled = False
        db.commit()

    assert client.get("/loans").status_code == 303
    home_loans_off = client.get("/")
    assert 'href="/loans"' not in home_loans_off.text

    obj3_off = client.get(f"/objects/{oid3}")
    assert "On loan" in obj3_off.text  # ordinary status value survives!
    assert "L-2026-011" not in obj3_off.text
    assert f'/objects/{oid3}?tab=loans' not in obj3_off.text
    assert "Surveyor Compass" not in client.get("/?q=Valley+County").text

    # Turn Loans back ON -> everything is restored identically!
    with app_instance.state.session_factory() as db:
        flag = db.get(FeatureFlag, "loans")
        assert flag is not None
        flag.enabled = True
        db.commit()

    restored_loan = client.get(f"/loans/{out_loan_id}")
    assert restored_loan.status_code == 200
    assert "Valley County Museum" in restored_loan.text
    assert "Signed Outgoing Agreement" in restored_loan.text
    assert ldoc_path.is_file()
    with app_instance.state.session_factory() as db:
        obj3 = db.get(CollectionObject, oid3)
        assert obj3 is not None and obj3.status == "On loan"
