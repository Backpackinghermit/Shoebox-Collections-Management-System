"""Phase 2 automated tests: Object CRUD, search/EAV, sorting/filtering, media, locations, locking, and audit."""

from __future__ import annotations

import io
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from app.models import (
    AuditLog,
    Client,
    CollectionObject,
    ObjectDocument,
    ObjectImage,
    User,
)
from app.security import hash_password
from app.services.location_service import create_location


def _make_png_bytes(color: tuple[int, int, int] = (45, 106, 79), size: tuple[int, int] = (640, 480)) -> bytes:
    img = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _bootstrap_users_and_login_admin(client: TestClient, app_instance) -> tuple[int, int]:
    """Complete setup as admin, create a regular user, and leave client logged in as admin."""
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Oakridge Historical Society",
            "admin_username": "admin",
            "admin_display_name": "Ada Registrar",
            "admin_password": "admin-password-123",
            "enable_exhibitions": "true",
            "backup_frequency": "daily",
        },
    )
    assert resp.status_code == 303

    with app_instance.state.session_factory() as db:
        admin = db.execute(select(User).where(User.username == "admin")).scalar_one()
        staff = User(
            username="curator",
            display_name="Carl Curator",
            password_hash=hash_password("curator-password-123"),
            role="user",
            is_active=True,
        )
        db.add(staff)
        db.commit()
        db.refresh(staff)
        return admin.id, staff.id


def test_object_crud_duplicate_validation_and_print_label(client: TestClient, app_instance) -> None:
    _bootstrap_users_and_login_admin(client, app_instance)

    with app_instance.state.session_factory() as db:
        building = create_location(db, name="Main Building")
        storage = create_location(db, name="Storage B-12", parent_id=building.id)
        storage_id = storage.id

    # Create an object with an initial primary image
    png_bytes = _make_png_bytes()
    create_resp = client.post(
        "/objects/new",
        data={
            "accession_number": "1987.014.003",
            "title": "Wedding Ring Quilt",
            "object_type": "Quilt",
            "maker": "Unknown, American",
            "date_display": "ca. 1890",
            "medium": "Cotton, indigo dye",
            "dimensions": "84 x 76 in.",
            "condition": "Fair",
            "condition_notes": "Small stain at lower left edge.",
            "description": "Pieced cotton top, hand quilted.",
            "credit_line": "Gift of H. Weller",
            "keywords": "textile, bedding, pieced",
            "notes": "Stored rolled on acid-free tube.",
            "status": "On view",
            "current_location_id": str(storage_id),
            "image_caption": "Overall front view",
        },
        files={"primary_image": ("quilt_front.png", png_bytes, "image/png")},
    )
    assert create_resp.status_code == 303
    detail_url = create_resp.headers["location"]
    assert detail_url.startswith("/objects/")
    obj_id = int(detail_url.split("/objects/")[1].split("?")[0])

    # Duplicate accession number must be rejected cleanly with 400
    dup_resp = client.post(
        "/objects/new",
        data={
            "accession_number": "1987.014.003",
            "title": "Another Object",
            "status": "In storage",
        },
    )
    assert dup_resp.status_code == 400
    assert "already in use" in dup_resp.text

    # Object page renders overview, chips, and automatic year extraction
    page = client.get(f"/objects/{obj_id}")
    assert page.status_code == 200
    assert "Wedding Ring Quilt" in page.text
    assert "Main Building &gt; Storage B-12" in page.text or "Storage B-12" in page.text
    assert "Overall front view" in page.text

    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, obj_id)
        assert obj is not None
        assert obj.date_start == 1890
        assert obj.date_end == 1890
        assert obj.version == 1

    # Print label view works
    label_page = client.get(f"/objects/{obj_id}/label")
    assert label_page.status_code == 200
    assert "1987.014.003" in label_page.text
    assert "Gift of H. Weller" in label_page.text

    # Delete cleans up record and disk image files
    with app_instance.state.session_factory() as db:
        im = db.execute(select(ObjectImage).where(ObjectImage.object_id == obj_id)).scalar_one()
        img_abs = app_instance.state.config.media_dir / im.file_path
        thumb_abs = app_instance.state.config.media_dir / im.thumb_path
        assert img_abs.is_file()
        assert thumb_abs.is_file()

    del_resp = client.post(
        f"/objects/{obj_id}/delete",
        data={"confirm_accession": "1987.014.003"},
    )
    assert del_resp.status_code == 303
    assert not img_abs.exists()
    assert not thumb_abs.exists()
    assert client.get(f"/objects/{obj_id}").status_code == 404


def test_optimistic_locking_blocks_stale_overwrite_and_preserves_draft(
    client: TestClient, app_instance
) -> None:
    _bootstrap_users_and_login_admin(client, app_instance)

    create_resp = client.post(
        "/objects/new",
        data={
            "accession_number": "2001.001.001",
            "title": "Stoneware Crock",
            "maker": "J. Bell",
            "status": "In storage",
            "notes": "Original note",
        },
    )
    obj_id = int(create_resp.headers["location"].split("/objects/")[1].split("?")[0])

    # First save using version=1 succeeds and bumps version to 2
    save1 = client.post(
        f"/objects/{obj_id}/edit",
        data={
            "version": "1",
            "accession_number": "2001.001.001",
            "title": "Stoneware Crock",
            "maker": "J. Bell Pottery",
            "status": "On view",
            "notes": "Updated by first editor",
        },
    )
    assert save1.status_code == 303

    # Second save submitting stale version=1 MUST be rejected with 409 Conflict
    stale_save = client.post(
        f"/objects/{obj_id}/edit",
        data={
            "version": "1",
            "accession_number": "2001.001.001",
            "title": "Stoneware Crock (Second Editor Draft)",
            "maker": "J. Bell",
            "status": "In storage",
            "notes": "Second editor unsaved note",
        },
    )
    assert stale_save.status_code == 409
    assert "Concurrent edit conflict" in stale_save.text
    assert "Ada Registrar" in stale_save.text
    # Draft input is preserved in the form, AND latest version=2 is offered
    assert "Stoneware Crock (Second Editor Draft)" in stale_save.text
    assert "Second editor unsaved note" in stale_save.text
    assert 'name="version" value="2"' in stale_save.text

    # Verify database was NOT overwritten by the stale submission
    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, obj_id)
        assert obj is not None
        assert obj.version == 2
        assert obj.title == "Stoneware Crock"
        assert obj.notes == "Updated by first editor"


def test_search_eav_custom_fields_sorting_filtering_and_hidden_module_exclusion(
    client: TestClient, app_instance
) -> None:
    _bootstrap_users_and_login_admin(client, app_instance)

    # Create two objects
    r1 = client.post(
        "/objects/new",
        data={
            "accession_number": "1990.010.001",
            "title": "Woven Coverlet",
            "date_display": "1845",
            "medium": "Wool, natural indigo dye",
            "status": "On view",
        },
    )
    oid1 = int(r1.headers["location"].split("/objects/")[1].split("?")[0])

    r2 = client.post(
        "/objects/new",
        data={
            "accession_number": "1990.010.002",
            "title": "Brass Compass",
            "date_display": "1912",
            "medium": "Brass and glass",
            "status": "Needs conservation",
        },
    )
    oid2 = int(r2.headers["location"].split("/objects/")[1].split("?")[0])

    # Admin adds typed EAV custom fields (text + number) with show_in_table=True
    cf1_resp = client.post(
        f"/objects/{oid1}/custom-fields",
        data={"label": "Donor Country", "field_type": "text", "show_in_table": "true"},
    )
    assert cf1_resp.status_code == 303
    cf2_resp = client.post(
        f"/objects/{oid1}/custom-fields",
        data={"label": "Box Number", "field_type": "number", "show_in_table": "true"},
    )
    assert cf2_resp.status_code == 303

    # Non-admin user cannot create custom fields (403)
    with TestClient(app_instance, follow_redirects=False) as staff_client:
        staff_client.post("/login", data={"username": "curator", "password": "curator-password-123"})
        forbidden = staff_client.post(
            f"/objects/{oid1}/custom-fields",
            data={"label": "Unauthorized Field", "field_type": "text"},
        )
        assert forbidden.status_code == 403

    # Populate custom field values on both objects
    client.post(
        f"/objects/{oid1}/edit",
        data={
            "version": "1",
            "accession_number": "1990.010.001",
            "title": "Woven Coverlet",
            "date_display": "1845",
            "medium": "Wool, natural indigo dye",
            "status": "On view",
            "cf_1": "Scotland",
            "cf_2": "12",
        },
    )
    client.post(
        f"/objects/{oid2}/edit",
        data={
            "version": "1",
            "accession_number": "1990.010.002",
            "title": "Brass Compass",
            "date_display": "1912",
            "medium": "Brass and glass",
            "status": "Needs conservation",
            "cf_1": "Canada",
            "cf_2": "3",
        },
    )

    # Live HTMX search matches Materials with match-location hint
    htmx_res = client.get(
        "/?q=indigo&scope=all",
        headers={"HX-Request": "true", "HX-Target": "objects-table-region"},
    )
    assert htmx_res.status_code == 200
    assert "Woven Coverlet" in htmx_res.text
    assert "Brass Compass" not in htmx_res.text
    assert "Matched in materials" in htmx_res.text

    # Search across typed EAV custom fields (scope=custom)
    cf_search = client.get("/?q=Scotland&scope=custom")
    assert cf_search.status_code == 200
    assert "Woven Coverlet" in cf_search.text
    assert "Brass Compass" not in cf_search.text
    assert "Matched in Donor Country" in cf_search.text

    # Numeric sort on EAV value_number (3 should come before 12, not lexicographic "12" < "3")
    num_sort = client.get("/?sort=cf:2&dir=asc")
    assert num_sort.status_code == 200
    assert num_sort.text.index("Brass Compass") < num_sort.text.index("Woven Coverlet")

    # Column header filter by year range
    year_filter = client.get("/?f_date_min=1900&f_date_max=1920")
    assert year_filter.status_code == 200
    assert "Brass Compass" in year_filter.text
    assert "Woven Coverlet" not in year_filter.text

    # Saved view filter + Add to custom list
    add_list_resp = client.post(
        "/objects/lists/add",
        data={"object_ids": f"{oid1},{oid2}", "new_list_name": "Priority Study"},
    )
    assert add_list_resp.status_code == 303
    list_page = client.get(add_list_resp.headers["location"])
    assert "Priority Study" in list_page.text
    assert "Woven Coverlet" in list_page.text
    assert "Brass Compass" in list_page.text

    # Client search matching: link a client to oid1 and verify search finds oid1 with match hint
    with app_instance.state.session_factory() as db:
        cl = Client(name="Alden Estate Trust")
        db.add(cl)
        db.flush()
        obj1 = db.get(CollectionObject, oid1)
        assert obj1 is not None
        obj1.client_id = cl.id
        db.commit()

    client_search = client.get("/?q=Alden+Estate")
    assert "Woven Coverlet" in client_search.text
    assert "Matched in client" in client_search.text
    assert "Brass Compass" not in client_search.text


def test_media_uploads_locations_move_history_and_audit_trail(
    client: TestClient, app_instance
) -> None:
    _bootstrap_users_and_login_admin(client, app_instance)

    with app_instance.state.session_factory() as db:
        bldg = create_location(db, name="Main Building")
        vault = create_location(db, name="Vault 1", parent_id=bldg.id)
        gallery = create_location(db, name="Gallery A", parent_id=bldg.id)
        vault_id, gallery_id = vault.id, gallery.id

    r = client.post(
        "/objects/new",
        data={
            "accession_number": "2020.005.009",
            "title": "Township Ledger",
            "status": "In storage",
            "current_location_id": str(vault_id),
        },
    )
    obj_id = int(r.headers["location"].split("/objects/")[1].split("?")[0])

    # Upload 2 images and verify disk storage, thumbnails, ordering, and primary flag
    img1_resp = client.post(
        f"/objects/{obj_id}/images",
        data={"caption": "Cover view", "make_primary": "true"},
        files={"file": ("cover.png", _make_png_bytes((120, 40, 40)), "image/png")},
    )
    assert img1_resp.status_code == 303

    img2_resp = client.post(
        f"/objects/{obj_id}/images",
        data={"caption": "Interior page 1"},
        files={"file": ("page1.png", _make_png_bytes((40, 80, 120)), "image/png")},
    )
    assert img2_resp.status_code == 303

    with app_instance.state.session_factory() as db:
        imgs = list(
            db.execute(
                select(ObjectImage)
                .where(ObjectImage.object_id == obj_id)
                .order_by(ObjectImage.sort_order.asc())
            ).scalars().all()
        )
        assert len(imgs) == 2
        assert imgs[0].is_primary is True
        assert imgs[1].is_primary is False
        for im in imgs:
            assert (app_instance.state.config.media_dir / im.file_path).is_file()
            thumb_file = app_instance.state.config.media_dir / im.thumb_path
            assert thumb_file.is_file()
            with Image.open(thumb_file) as th:
                assert th.size[0] <= 240 and th.size[1] <= 240
        first_id, second_id = imgs[0].id, imgs[1].id

    # Set second image as primary (should also move it to front position), reorder, caption, delete
    assert client.post(f"/objects/{obj_id}/images/{second_id}/primary").status_code == 303
    with app_instance.state.session_factory() as db:
        reordered = list(
            db.execute(
                select(ObjectImage)
                .where(ObjectImage.object_id == obj_id)
                .order_by(ObjectImage.sort_order.asc())
            ).scalars().all()
        )
        assert [im.id for im in reordered] == [second_id, first_id]
        assert reordered[0].is_primary is True and reordered[0].sort_order == 0
    assert client.post(
        f"/objects/{obj_id}/images/{second_id}/reorder",
        data={"direction": "up"},
    ).status_code == 303
    assert client.post(
        f"/objects/{obj_id}/images/{second_id}/caption",
        data={"caption": "Annotated title page"},
    ).status_code == 303
    assert client.post(f"/objects/{obj_id}/images/{first_id}/delete").status_code == 303

    # Upload and verify an attached PDF document on disk (zero DB blobs)
    pdf_bytes = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"
    doc_resp = client.post(
        f"/objects/{obj_id}/documents",
        data={"title": "2026 Conservation Report", "doc_type": "Condition report"},
        files={"file": ("conservation_2026.pdf", pdf_bytes, "application/pdf")},
    )
    assert doc_resp.status_code == 303

    with app_instance.state.session_factory() as db:
        doc = db.execute(select(ObjectDocument).where(ObjectDocument.object_id == obj_id)).scalar_one()
        doc_path: Path = app_instance.state.config.media_dir / doc.file_path
        assert doc_path.is_file()
        assert doc_path.read_bytes() == pdf_bytes
        doc_id = doc.id

    docs_tab = client.get(f"/objects/{obj_id}?tab=documents")
    assert "2026 Conservation Report" in docs_tab.text

    # Move object atomically and verify location history
    move_resp = client.post(
        f"/objects/{obj_id}/move",
        data={
            "to_location_id": str(gallery_id),
            "reason": "Installed for Township Bicentennial",
            "return_tab": "locations",
        },
    )
    assert move_resp.status_code == 303

    loc_tab = client.get(f"/objects/{obj_id}?tab=locations")
    assert "Main Building &gt; Vault 1" in loc_tab.text
    assert "Main Building &gt; Gallery A" in loc_tab.text
    assert "Installed for Township Bicentennial" in loc_tab.text

    # Delete attached document and verify disk cleanup
    assert client.post(f"/objects/{obj_id}/documents/{doc_id}/delete").status_code == 303
    assert not doc_path.exists()

    # Verify audit trail records all actions and renders on History sub-tab
    hist_tab = client.get(f"/objects/{obj_id}?tab=history")
    assert hist_tab.status_code == 200
    assert "Created object 2020.005.009" in hist_tab.text
    assert "Moved 2020.005.009" in hist_tab.text
    assert "Attached document" in hist_tab.text

    with app_instance.state.session_factory() as db:
        logs = list(
            db.execute(
                select(AuditLog).where(AuditLog.entity_type == "object", AuditLog.entity_id == str(obj_id))
            ).scalars().all()
        )
        actions = {log.action for log in logs}
        assert {"create", "upload_image", "delete_image", "upload_document", "delete_document", "move"} <= actions


def test_seeded_200_objects_pagination_navigation_and_admin_gear_visibility(
    client: TestClient, app_instance
) -> None:
    from app.services.seed_service import seed_demo_data

    _bootstrap_users_and_login_admin(client, app_instance)
    with app_instance.state.session_factory() as db:
        seed_demo_data(db, app_instance.state.config, count=200, generate_images=False)

    # Admin sees Settings gear, page 1 of 2 for active objects, and completed objects on /completed
    with app_instance.state.session_factory() as db:
        active_total = len(
            list(
                db.execute(
                    select(CollectionObject.id).where(CollectionObject.status != "Completed / Returned")
                )
                .scalars()
                .all()
            )
        )
        completed_total = 200 - active_total
    assert active_total > 100 and completed_total > 0

    home_admin = client.get("/")
    assert home_admin.status_code == 200
    assert 'aria-label="Settings"' in home_admin.text
    assert f"Page 1 of 2 ({active_total} matching objects)" in home_admin.text

    comp_admin = client.get("/completed")
    assert comp_admin.status_code == 200
    assert f"{completed_total} of {completed_total} objects" in comp_admin.text

    page2 = client.get("/?page=2")
    assert page2.status_code == 200
    assert "Page 2 of 2" in page2.text

    # Search 'indigo' across 200 seeded objects returns matching items with match-location hints
    search_res = client.get("/?q=indigo")
    assert search_res.status_code == 200
    assert "Matched in" in search_res.text
    assert 'objects match “indigo”' in search_res.text

    # Previous / Next object navigation works
    with app_instance.state.session_factory() as db:
        ordered = list(
            db.execute(
                select(CollectionObject).order_by(CollectionObject.accession_number.asc()).limit(3)
            ).scalars().all()
        )
        middle_id = ordered[1].id
        first_id = ordered[0].id
        third_id = ordered[2].id

    detail_mid = client.get(f"/objects/{middle_id}")
    assert detail_mid.status_code == 200
    assert f'href="/objects/{first_id}"' in detail_mid.text
    assert f'href="/objects/{third_id}"' in detail_mid.text

    # Regular user does NOT see Settings gear icon
    with TestClient(app_instance, follow_redirects=False) as staff_client:
        staff_client.post("/login", data={"username": "curator", "password": "curator-password-123"})
        home_staff = staff_client.get("/")
        assert home_staff.status_code == 200
        assert 'aria-label="Settings"' not in home_staff.text


def test_multiple_image_uploads_on_create_and_detail(client: TestClient, app_instance) -> None:
    _bootstrap_users_and_login_admin(client, app_instance)

    # New object page renders multi-select image input
    new_html = client.get("/objects/new").text
    assert 'name="primary_image"' in new_html
    assert "multiple" in new_html

    png1 = _make_png_bytes((200, 50, 50))
    png2 = _make_png_bytes((50, 200, 50))
    png3 = _make_png_bytes((50, 50, 200))

    # 1. Create an object with 3 images in one submission
    resp = client.post(
        "/objects/new",
        data={"accession_number": "2026.555", "title": "Multi Photo Vase", "status": "In storage"},
        files=[
            ("primary_image", ("front.png", png1, "image/png")),
            ("primary_image", ("back.png", png2, "image/png")),
            ("primary_image", ("base.png", png3, "image/png")),
        ],
    )
    assert resp.status_code == 303
    obj_id = int(resp.headers["location"].split("/objects/")[1].split("?")[0])

    with app_instance.state.session_factory() as db:
        imgs = list(
            db.execute(
                select(ObjectImage)
                .where(ObjectImage.object_id == obj_id)
                .order_by(ObjectImage.sort_order.asc())
            )
            .scalars()
            .all()
        )
        assert len(imgs) == 3
        assert [im.original_filename for im in imgs] == ["front.png", "back.png", "base.png"]
        assert [im.is_primary for im in imgs] == [True, False, False]
        assert [im.sort_order for im in imgs] == [0, 1, 2]
        for im in imgs:
            assert (app_instance.state.config.media_dir / im.thumb_path).is_file()

    # Detail page upload dialog also supports multiple selection
    detail_html = client.get(f"/objects/{obj_id}").text
    assert 'id="upload_img_file"' in detail_html
    assert "multiple" in detail_html

    # 2. Upload 2 more images on the object detail page with make_primary=true
    r_add = client.post(
        f"/objects/{obj_id}/images",
        data={"caption": "Detail shots", "make_primary": "true"},
        files=[
            ("file", ("detail1.png", _make_png_bytes((10, 10, 10)), "image/png")),
            ("file", ("detail2.png", _make_png_bytes((240, 240, 240)), "image/png")),
        ],
    )
    assert r_add.status_code == 303
    assert "msg=images_added" in r_add.headers["location"]

    with app_instance.state.session_factory() as db:
        imgs2 = list(
            db.execute(
                select(ObjectImage)
                .where(ObjectImage.object_id == obj_id)
                .order_by(ObjectImage.sort_order.asc())
            )
            .scalars()
            .all()
        )
        assert len(imgs2) == 5
        primary_names = [im.original_filename for im in imgs2 if im.is_primary]
        assert primary_names == ["detail1.png"]
        assert imgs2[0].original_filename == "detail1.png" and imgs2[0].sort_order == 0
        # Captions are ignored when uploading multiple images at once
        assert all(im.caption is None for im in imgs2 if im.original_filename in ("detail1.png", "detail2.png"))

    # 3. Partial batch failure keeps valid image and reports error for invalid file
    r_part = client.post(
        f"/objects/{obj_id}/images",
        files=[
            ("file", ("good.png", _make_png_bytes((99, 99, 99)), "image/png")),
            ("file", ("broken.png", b"not-a-valid-image", "image/png")),
        ],
    )
    assert r_part.status_code == 303
    assert "msg=image_added" in r_part.headers["location"]
    assert "err=" in r_part.headers["location"]
    assert "broken.png" in r_part.headers["location"]
    with app_instance.state.session_factory() as db:
        assert len(list(db.execute(select(ObjectImage).where(ObjectImage.object_id == obj_id)).scalars().all())) == 6


def test_web_preview_generation_lazy_regeneration_and_cleanup(client: TestClient, app_instance) -> None:
    from app.services.media_service import preview_rel_for_image

    _bootstrap_users_and_login_admin(client, app_instance)

    big_png = _make_png_bytes((60, 110, 160), size=(3200, 2400))
    resp = client.post(
        "/objects/new",
        data={"accession_number": "2026.777", "title": "Large Archival Map", "status": "In storage"},
        files={"primary_image": ("archival_map.png", big_png, "image/png")},
    )
    assert resp.status_code == 303
    obj_id = int(resp.headers["location"].split("/objects/")[1].split("?")[0])

    with app_instance.state.session_factory() as db:
        im = db.execute(select(ObjectImage).where(ObjectImage.object_id == obj_id)).scalar_one()
        img_id = im.id
        img_file_path = im.file_path
        assert im.width == 3200 and im.height == 2400

    preview_abs = app_instance.state.config.media_dir / preview_rel_for_image(img_file_path)
    assert preview_abs.is_file()
    with Image.open(preview_abs) as pv:
        assert max(pv.size) == 1600

    # Object page loads the fast preview URL in the main viewer and provides fullSrc for lightbox
    detail_html = client.get(f"/objects/{obj_id}").text
    assert f'src="/objects/{obj_id}/images/{img_id}/preview"' in detail_html
    assert f"/media/{img_file_path}" in detail_html

    # Preview route serves JPEG with long-lived immutable Cache-Control
    pv_resp = client.get(f"/objects/{obj_id}/images/{img_id}/preview")
    assert pv_resp.status_code == 200
    assert pv_resp.headers["content-type"].startswith("image/jpeg")
    assert "immutable" in pv_resp.headers.get("cache-control", "")

    # Simulate legacy photo without a preview: deleting preview lazily regenerates it on request
    preview_abs.unlink()
    assert not preview_abs.exists()
    pv_regen = client.get(f"/objects/{obj_id}/images/{img_id}/preview")
    assert pv_regen.status_code == 200
    assert preview_abs.is_file()

    # Deleting the image also removes the cached preview file
    del_resp = client.post(f"/objects/{obj_id}/images/{img_id}/delete")
    assert del_resp.status_code == 303
    assert not preview_abs.exists()


def test_in_place_preview_switching_hooks_and_metadata(client: TestClient, app_instance) -> None:
    _bootstrap_users_and_login_admin(client, app_instance)

    resp = client.post(
        "/objects/new",
        data={"accession_number": "2026.778", "title": "Multi-Photo Teapot", "status": "In storage"},
        files={"primary_image": ("front.png", _make_png_bytes((100, 120, 140), size=(640, 480)), "image/png")},
    )
    assert resp.status_code == 303
    obj_id = int(resp.headers["location"].split("/objects/")[1].split("?")[0])

    add_resp = client.post(
        f"/objects/{obj_id}/images",
        data={"caption": "Maker's mark on base"},
        files={"file": ("base.png", _make_png_bytes((200, 180, 160), size=(800, 600)), "image/png")},
    )
    assert add_resp.status_code == 303

    with app_instance.state.session_factory() as db:
        imgs = list(
            db.execute(
                select(ObjectImage)
                .where(ObjectImage.object_id == obj_id)
                .order_by(ObjectImage.sort_order.asc())
            )
            .scalars()
            .all()
        )
        assert len(imgs) == 2
        img1_id, img2_id = imgs[0].id, imgs[1].id

    html = client.get(f"/objects/{obj_id}").text
    # In-place click handlers on thumbnails and prev/next arrows (with href fallback preserved)
    assert f'onclick="return selectActiveImageById(event, {img1_id})"' in html
    assert f'onclick="return selectActiveImageById(event, {img2_id})"' in html
    assert 'onclick="return stepActivePreview(event, -1)"' in html
    assert 'onclick="return stepActivePreview(event, 1)"' in html
    # Elements swapped client-side without full reload
    assert 'id="active-preview-img"' in html
    assert 'id="active-image-caption"' in html
    assert 'id="active-image-meta"' in html
    assert 'id="active-image-primary-form"' in html
    assert 'id="active-image-primary-badge"' in html
    assert 'id="active-image-delete-form"' in html
    assert 'id="caption-dialog-form"' in html
    assert 'onclick="openImageLightbox(_activeImgIdx)"' in html
    # Embedded metadata for client-side swap
    assert "Maker's mark on base" in html or "Maker\\u0027s mark on base" in html
    assert "800×600" in html or "800\\u00d7600" in html
    assert "isPrimary: true" in html
    assert "isPrimary: false" in html




