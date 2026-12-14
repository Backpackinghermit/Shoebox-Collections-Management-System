"""Phase 4 tests: CSV/XLSX Import Wizard, validation & error CSV, dry-run modes, image linking, undo, and export."""

from __future__ import annotations

import csv
import io
from pathlib import Path

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from PIL import Image
from sqlalchemy import select

from app.models import (
    CollectionObject,
    Exhibition,
    ExhibitionObject,
    FeatureFlag,
    ImportJob,
    ImportMapping,
    ObjectImage,
    User,
)
from app.security import hash_password


def _make_xlsx_bytes(rows: list[list[object]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _bootstrap_admin_and_staff(client: TestClient, app_instance) -> None:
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


def test_import_admin_permissions_and_xls_rejection(client: TestClient, app_instance) -> None:
    _bootstrap_admin_and_staff(client, app_instance)

    # Regular user cannot access Settings -> Import & export or Export endpoint
    with TestClient(app_instance, follow_redirects=False) as staff_client:
        staff_client.post("/login", data={"username": "volunteer", "password": "volunteer-password-123"})
        assert staff_client.get("/settings/import-export").status_code == 403
        assert staff_client.get("/settings/export?format=csv").status_code == 403

    # Legacy .xls upload is rejected with friendly guidance
    xls_resp = client.post(
        "/settings/import/upload",
        files={"file": ("legacy.xls", b"fake-xls-binary", "application/vnd.ms-excel")},
    )
    assert xls_resp.status_code == 303
    hub = client.get(xls_resp.headers["location"])
    assert ".xlsx or .csv" in hub.text


def test_csv_encoding_header_detection_mapping_custom_fields_and_image_folder(
    client: TestClient, app_instance, tmp_path: Path
) -> None:
    _bootstrap_admin_and_staff(client, app_instance)

    # Create a local folder with one valid PNG image
    photo_dir = tmp_path / "incoming_photos"
    photo_dir.mkdir()
    img = Image.new("RGB", (500, 400), color=(45, 106, 79))
    img.save(photo_dir / "quilt_01.png", format="PNG")

    # Semicolon-delimited Windows-1252 CSV with a banner title on Row 1 and accented characters
    csv_text = (
        "Oakridge Collection Inventory Export\n"
        "Acc. No.;Title;Materials;Current Location;Gift Date;Box Count;Photo\n"
        "1988.010.001;Café Coverlet;Wool, natural|indigo dye;Annex > Room 2;05/14/1988;2;quilt_01.png\n"
        "1988.010.002;Linen Sampler;Silk|linen;Annex > Room 2;1989-11-03;1;missing_photo.png\n"
    )
    cp1252_bytes = csv_text.encode("cp1252")

    up = client.post(
        "/settings/import/upload",
        files={"file": ("inventory_cp1252.csv", cp1252_bytes, "text/csv")},
    )
    assert up.status_code == 303
    token = up.headers["location"].split("/settings/import/")[1].split("/")[0]

    # Step 1 Preview should detect header row 2 and 2 data rows
    prev = client.get(f"/settings/import/{token}/preview")
    assert prev.status_code == 200
    assert "Café Coverlet" in prev.text
    assert 'name="header_row" value="2"' in prev.text

    # Step 2: Create two custom fields inline (date + number) and map columns + save reusable mapping
    map_page = client.get(f"/settings/import/{token}/map")
    assert map_page.status_code == 200

    assert client.post(
        f"/settings/import/{token}/custom-field",
        data={"label": "Gift Date", "field_type": "date", "map_column_index": "4"},
    ).status_code == 303
    assert client.post(
        f"/settings/import/{token}/custom-field",
        data={"label": "Box Count", "field_type": "number", "map_column_index": "5"},
    ).status_code == 303

    save_map_resp = client.post(
        f"/settings/import/{token}/map",
        data={
            "col_0": "core:accession_number",
            "col_1": "core:title",
            "col_2": "core:medium",
            "col_3": "core:current_location",
            "col_4": "cf:1",
            "col_5": "cf:2",
            "col_6": "special:image_filenames",
            "multi_value_delimiter": "|",
            "image_folder": str(photo_dir),
            "auto_create_locations": "true",
            "auto_add_choices": "true",
            "save_mapping_name": "Annex Inventory Template",
        },
    )
    assert save_map_resp.status_code == 303

    with app_instance.state.session_factory() as db:
        saved_tpl = db.execute(select(ImportMapping)).scalar_one()
        assert saved_tpl.name == "Annex Inventory Template"

    # Step 3 & 4: Validate shows 2 to create, 0 errors, warnings for new location + missing_photo.png
    val_page = client.get(f"/settings/import/{token}/validate")
    assert val_page.status_code == 200
    assert "missing_photo.png" in val_page.text
    assert "Annex &gt; Room 2" in val_page.text

    # Step 5: Commit in a single transaction
    commit_resp = client.post(
        f"/settings/import/{token}/commit",
        data={"mode": "skip"},
    )
    assert commit_resp.status_code == 303

    with app_instance.state.session_factory() as db:
        o1 = db.execute(select(CollectionObject).where(CollectionObject.accession_number == "1988.010.001")).scalar_one()
        assert o1.title == "Café Coverlet"
        assert o1.medium == "Wool, natural, indigo dye"
        assert o1.current_location is not None
        assert o1.current_location.full_path == "Annex > Room 2"

        imgs = list(db.execute(select(ObjectImage).where(ObjectImage.object_id == o1.id)).scalars().all())
        assert len(imgs) == 1
        assert imgs[0].is_primary is True
        assert (app_instance.state.config.media_dir / imgs[0].file_path).is_file()
        assert (app_instance.state.config.media_dir / imgs[0].thumb_path).is_file()


def test_validation_error_report_csv_and_blocking(client: TestClient, app_instance) -> None:
    _bootstrap_admin_and_staff(client, app_instance)

    # Create a number custom field to test type validation
    r = client.post(
        "/objects/new",
        data={"accession_number": "2000.001.001", "title": "Seed Item"},
    )
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])
    client.post(f"/objects/{oid}/custom-fields", data={"label": "Weight Grams", "field_type": "number"})

    xlsx_bytes = _make_xlsx_bytes(
        [
            ["Accession #", "Title", "Weight Grams"],
            ["2025.001.001", "Valid Stoneware Jug", "450.5"],
            ["2025.001.001", "Duplicate In File", "120"],
            ["2025.001.003", "", "not-a-number"],
            ["X" * 105, "Overlong Accession", "10"],
        ]
    )

    up = client.post(
        "/settings/import/upload",
        files={"file": ("bad_rows.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    token = up.headers["location"].split("/settings/import/")[1].split("/")[0]
    client.get(f"/settings/import/{token}/map")
    client.post(
        f"/settings/import/{token}/map",
        data={
            "col_0": "core:accession_number",
            "col_1": "core:title",
            "col_2": "cf:1",
        },
    )

    # Download Error Report CSV
    err_csv_resp = client.get(f"/settings/import/{token}/errors.csv")
    assert err_csv_resp.status_code == 200
    assert err_csv_resp.content.startswith(b"\xef\xbb\xbf")
    parsed_err = list(csv.DictReader(io.StringIO(err_csv_resp.content.decode("utf-8-sig"))))
    messages = " | ".join(row["message"] for row in parsed_err)
    assert "Duplicate Accession #" in messages
    assert "Missing required Title" in messages
    assert "not a valid number" in messages
    assert "maximum is 100" in messages

    # Commit WITHOUT skip_error_rows is rejected and writes 0 new objects
    blocked = client.post(f"/settings/import/{token}/commit", data={"mode": "skip"})
    assert blocked.status_code == 303
    assert "err=" in blocked.headers["location"]

    # Commit WITH skip_error_rows=true imports only the 1 valid row
    allowed = client.post(
        f"/settings/import/{token}/commit",
        data={"mode": "skip", "skip_error_rows": "true"},
    )
    assert allowed.status_code == 303
    with app_instance.state.session_factory() as db:
        valid_obj = db.execute(
            select(CollectionObject).where(CollectionObject.accession_number == "2025.001.001")
        ).scalar_one_or_none()
        assert valid_obj is not None
        assert valid_obj.title == "Valid Stoneware Jug"


def test_dry_run_modes_update_undo_and_csv_xlsx_exports(client: TestClient, app_instance) -> None:
    _bootstrap_admin_and_staff(client, app_instance)

    # Create an existing object in DB
    r = client.post(
        "/objects/new",
        data={
            "accession_number": "1995.004.001",
            "title": "Original Basket Title",
            "medium": "Split oak",
            "status": "On view",
        },
    )
    existing_id = int(r.headers["location"].split("/objects/")[1].split("?")[0])

    # Put existing object in an exhibition, then turn Exhibitions OFF to test Rule 6 (full export includes everything)
    with app_instance.state.session_factory() as db:
        exh = Exhibition(name="Hidden Basketry Show", status="planned")
        db.add(exh)
        db.flush()
        db.add(ExhibitionObject(exhibition_id=exh.id, object_id=existing_id))
        flag = db.get(FeatureFlag, "exhibitions")
        assert flag is not None
        flag.enabled = False
        db.commit()

    # Upload XLSX with 1 existing record (updated title/medium) and 1 new record
    xlsx_bytes = _make_xlsx_bytes(
        [
            ["Accession #", "Title", "Materials", "Status"],
            ["1995.004.001", "Updated Woven Basket", "White oak splint", "On view"],
            ["1995.004.002", "New Birchbark Box", "Birchbark, sweetgrass", "In storage"],
        ]
    )
    up = client.post(
        "/settings/import/upload",
        files={"file": ("update_batch.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    token = up.headers["location"].split("/settings/import/")[1].split("/")[0]
    client.get(f"/settings/import/{token}/map")
    client.post(
        f"/settings/import/{token}/map",
        data={
            "col_0": "core:accession_number",
            "col_1": "core:title",
            "col_2": "core:medium",
            "col_3": "core:status",
        },
    )

    # Check create_new mode flags existing Accession # as an error
    create_new_view = client.get(f"/settings/import/{token}/validate?mode=create_new")
    assert "already exists in collection" in create_new_view.text

    # Switch to update mode and commit
    update_view = client.get(f"/settings/import/{token}/validate?mode=update")
    assert "Commit import (1 new, 1 updated)" in update_view.text

    commit_resp = client.post(f"/settings/import/{token}/commit", data={"mode": "update"})
    assert commit_resp.status_code == 303

    with app_instance.state.session_factory() as db:
        updated_obj = db.get(CollectionObject, existing_id)
        assert updated_obj is not None
        assert updated_obj.title == "Updated Woven Basket"
        assert updated_obj.medium == "White oak splint"
        assert updated_obj.version == 2

        new_obj = db.execute(
            select(CollectionObject).where(CollectionObject.accession_number == "1995.004.002")
        ).scalar_one_or_none()
        assert new_obj is not None
        job = db.execute(select(ImportJob).order_by(ImportJob.id.desc())).scalars().first()
        assert job is not None
        assert job.created_count == 1 and job.updated_count == 1
        job_id = job.id

    # Test Full CSV export (UTF-8 BOM + includes hidden exhibition membership!) and View XLSX export
    csv_export = client.get("/settings/export?format=csv&export_scope=full")
    assert csv_export.status_code == 200
    assert csv_export.content.startswith(b"\xef\xbb\xbf")
    csv_text = csv_export.content.decode("utf-8-sig")
    assert "Updated Woven Basket" in csv_text
    assert "New Birchbark Box" in csv_text
    assert "Hidden Basketry Show" in csv_text

    xlsx_export = client.get("/settings/export?format=xlsx&export_scope=view&view=on_view")
    assert xlsx_export.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx_export.content))
    ws = wb.active
    assert ws is not None
    exported_rows = list(ws.iter_rows(values_only=True))
    assert len(exported_rows) == 2  # Header + 1 'On view' object (In storage object excluded)
    assert exported_rows[1][0] == "1995.004.001"

    # UNDO IMPORT -> deletes 1995.004.002 and restores 1995.004.001 back to "Original Basket Title" & "Split oak"!
    undo_resp = client.post(f"/settings/import/jobs/{job_id}/undo")
    assert undo_resp.status_code == 303

    with app_instance.state.session_factory() as db:
        restored = db.get(CollectionObject, existing_id)
        assert restored is not None
        assert restored.title == "Original Basket Title"
        assert restored.medium == "Split oak"

        deleted_new = db.execute(
            select(CollectionObject).where(CollectionObject.accession_number == "1995.004.002")
        ).scalar_one_or_none()
        assert deleted_new is None

        undone_job = db.get(ImportJob, job_id)
        assert undone_job is not None and undone_job.status == "undone"
