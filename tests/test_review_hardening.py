"""Regression tests for code review hardening items."""

from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image
from sqlalchemy import select

from app.models import (
    CollectionObject,
    ConditionReport,
    ImportJob,
    ListItem,
    ObjectDocument,
    ObjectImage,
    ObjectList,
    User,
)
from app.security import hash_password
from app.services.backup_service import (
    create_backup_to_folder,
    record_scheduled_backup_error,
    restore_from_backup_archive,
)
from app.services.export_service import export_collection_csv, sanitize_csv_cell
from app.services.import_service import (
    ValidationIssue,
    build_error_report_csv,
    find_objects_edited_since_import,
    undo_import_job,
)
from app.services.media_service import ensure_image_preview, preview_rel_for_image
from app.services.report_service import stream_report_csv


def _make_xlsx_bytes(rows: list[list[object]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _bootstrap_admin(client: TestClient, app_instance) -> None:
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Oakridge Historical Society",
            "admin_username": "admin",
            "admin_display_name": "Ada Registrar",
            "admin_password": "admin-password-123",
            "enable_exhibitions": "true",
            "enable_condition_reports": "true",
            "backup_frequency": "daily",
        },
    )
    assert resp.status_code == 303
    with app_instance.state.session_factory() as db:
        db.add(
            User(
                username="staff",
                display_name="Sam Staff",
                password_hash=hash_password("staff-password-123"),
                role="user",
                is_active=True,
            )
        )
        db.commit()


def test_demo_login_returns_404_outside_demo_mode(client: TestClient, app_instance) -> None:
    _bootstrap_admin(client, app_instance)
    resp = client.post("/login/demo", data={"role": "admin"})
    assert resp.status_code == 404


def test_authenticated_media_and_traversal_protection(client: TestClient, app_instance) -> None:
    _bootstrap_admin(client, app_instance)

    r = client.post(
        "/objects/new",
        data={"accession_number": "2026.001.001", "title": "Protected Artifact"},
    )
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])

    img_buf = io.BytesIO()
    Image.new("RGB", (120, 90), color=(40, 90, 70)).save(img_buf, format="PNG")
    assert (
        client.post(
            f"/objects/{oid}/images",
            files={"file": ("artifact.png", img_buf.getvalue(), "image/png")},
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/objects/{oid}/documents",
            files={"file": ("report.pdf", b"%PDF-1.4 confidential report", "application/pdf")},
            data={"title": "Confidential Report"},
        ).status_code
        == 303
    )

    with app_instance.state.session_factory() as db:
        im = db.execute(select(ObjectImage).where(ObjectImage.object_id == oid)).scalar_one()
        doc = db.execute(select(ObjectDocument).where(ObjectDocument.object_id == oid)).scalar_one()
        img_rel = im.file_path
        doc_rel = doc.file_path

    # Logged-in user can fetch image and doc (doc has attachment + no-store)
    ok_img = client.get(f"/media/{img_rel}")
    assert ok_img.status_code == 200
    assert "private" in ok_img.headers.get("cache-control", "")

    ok_doc = client.get(f"/media/{doc_rel}")
    assert ok_doc.status_code == 200
    assert "attachment" in ok_doc.headers.get("content-disposition", "")
    assert "no-store" in ok_doc.headers.get("cache-control", "")

    # Path traversal is blocked
    assert client.get("/media/../collections.db").status_code == 404
    assert client.get("/media/images/../../collections.db").status_code == 404

    # Anonymous requests are redirected to /login
    with TestClient(app_instance, follow_redirects=False) as anon:
        assert anon.get(f"/media/{img_rel}").status_code == 303
        assert anon.get(f"/media/{doc_rel}").status_code == 303

    # Deactivated user is also rejected
    with TestClient(app_instance, follow_redirects=False) as staff:
        assert staff.post("/login", data={"username": "staff", "password": "staff-password-123"}).status_code == 303
        assert staff.get(f"/media/{img_rel}").status_code == 200
        with app_instance.state.session_factory() as db:
            u = db.execute(select(User).where(User.username == "staff")).scalar_one()
            u.is_active = False
            db.commit()
        assert staff.get(f"/media/{img_rel}").status_code == 303


def test_password_change_revokes_other_sessions(client: TestClient, app_instance) -> None:
    _bootstrap_admin(client, app_instance)

    with TestClient(app_instance, follow_redirects=False) as c1, TestClient(
        app_instance, follow_redirects=False
    ) as c2:
        assert c1.post("/login", data={"username": "staff", "password": "staff-password-123"}).status_code == 303
        assert c2.post("/login", data={"username": "staff", "password": "staff-password-123"}).status_code == 303
        old_token = c1.cookies.get(app_instance.state.config.session_cookie_name)

        pw_resp = c1.post(
            "/profile/password",
            data={"current_password": "staff-password-123", "new_password": "new-staff-password-456"},
        )
        assert pw_resp.status_code == 200
        assert "signed out" in pw_resp.text.lower()

        new_token = c1.cookies.get(app_instance.state.config.session_cookie_name)
        assert new_token and new_token != old_token

        # Current browser stays signed in with rotated cookie
        assert c1.get("/").status_code == 200
        # Other session is revoked immediately
        assert c2.get("/").status_code == 303


def test_undo_import_protects_post_import_attachments_and_cleans_previews(
    client: TestClient, app_instance, tmp_path: Path
) -> None:
    _bootstrap_admin(client, app_instance)
    photo_dir = tmp_path / "import_photos"
    photo_dir.mkdir()
    Image.new("RGB", (400, 300), color=(30, 80, 120)).save(photo_dir / "seed.png", format="PNG")

    xlsx = _make_xlsx_bytes(
        [
            ["Accession #", "Title", "Photo"],
            ["2026.010.001", "Imported With Photo", "seed.png"],
        ]
    )
    up = client.post(
        "/settings/import/upload",
        files={"file": ("with_photo.xlsx", xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    token = up.headers["location"].split("/settings/import/")[1].split("/")[0]
    client.get(f"/settings/import/{token}/map")
    client.post(
        f"/settings/import/{token}/map",
        data={
            "col_0": "core:accession_number",
            "col_1": "core:title",
            "col_2": "special:image_filenames",
            "image_folder": str(photo_dir),
        },
    )
    assert client.post(f"/settings/import/{token}/commit", data={"mode": "skip"}).status_code == 303

    with app_instance.state.session_factory() as db:
        job = db.execute(select(ImportJob).order_by(ImportJob.id.desc())).scalars().first()
        assert job is not None
        job_id = job.id
        obj = db.execute(select(CollectionObject).where(CollectionObject.accession_number == "2026.010.001")).scalar_one()
        oid = obj.id
        im = db.execute(select(ObjectImage).where(ObjectImage.object_id == oid)).scalar_one()
        seed_preview = ensure_image_preview(app_instance.state.config, im.file_path)
        assert seed_preview.is_file()
        # The image created by the import itself must NOT falsely flag as edited afterwards
        assert find_objects_edited_since_import(db, job_id) == []

    # Add a later photo (version does NOT bump)
    later_img = io.BytesIO()
    Image.new("RGB", (100, 100), color=(200, 60, 60)).save(later_img, format="PNG")
    assert (
        client.post(
            f"/objects/{oid}/images",
            files={"file": ("later.png", later_img.getvalue(), "image/png")},
        ).status_code
        == 303
    )

    with app_instance.state.session_factory() as db:
        admin = db.execute(select(User).where(User.username == "admin")).scalar_one()
        edited = find_objects_edited_since_import(db, job_id)
        assert [o.id for o in edited] == [oid]

        try:
            undo_import_job(db, app_instance.state.config, job_id=job_id, user=admin, confirm_discard_edits=False)
            assert False, "Expected undo_import_job to refuse without confirmation"
        except ValueError as exc:
            assert "discard those later edits" in str(exc)

        # Also confirm document, condition report, child part, and list item each trigger detection on a fresh import
        db.commit()

    # Confirm with confirm_discard_edits=True deletes object and removes web preview files
    with app_instance.state.session_factory() as db:
        admin = db.execute(select(User).where(User.username == "admin")).scalar_one()
        img_paths = [
            (im.file_path, im.thumb_path)
            for im in db.execute(select(ObjectImage).where(ObjectImage.object_id == oid)).scalars().all()
        ]
        undo_import_job(db, app_instance.state.config, job_id=job_id, user=admin, confirm_discard_edits=True)
        assert db.get(CollectionObject, oid) is None
        for fp, tp in img_paths:
            assert not (app_instance.state.config.media_dir / fp).exists()
            assert not (app_instance.state.config.media_dir / tp).exists()
            assert not (app_instance.state.config.media_dir / preview_rel_for_image(fp)).exists()

    # Verify doc, condition report, part, and list membership individually flag created imports
    for kind in ("doc", "condition_report", "part", "list"):
        x = _make_xlsx_bytes([["Accession #", "Title"], [f"2026.020.{kind}", f"Item {kind}"]])
        u = client.post(
            "/settings/import/upload",
            files={"file": (f"{kind}.xlsx", x, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        t = u.headers["location"].split("/settings/import/")[1].split("/")[0]
        client.get(f"/settings/import/{t}/map")
        client.post(f"/settings/import/{t}/map", data={"col_0": "core:accession_number", "col_1": "core:title"})
        assert client.post(f"/settings/import/{t}/commit", data={"mode": "skip"}).status_code == 303

        with app_instance.state.session_factory() as db:
            j = db.execute(select(ImportJob).order_by(ImportJob.id.desc())).scalars().first()
            o = db.execute(select(CollectionObject).where(CollectionObject.accession_number == f"2026.020.{kind}")).scalar_one()
            assert j is not None
            assert find_objects_edited_since_import(db, j.id) == []
            future = datetime.now(timezone.utc) + timedelta(seconds=5)
            if kind == "doc":
                db.add(ObjectDocument(object_id=o.id, title="Later PDF", file_path="docs/x.pdf", original_filename="x.pdf", mime_type="application/pdf", file_size=10, sha256="0" * 64, uploaded_at=future))
            elif kind == "condition_report":
                db.add(
                    ConditionReport(
                        object_id=o.id,
                        checked_date=date.today(),
                        overall_condition="Fair",
                        summary_notes="Check",
                        created_at=future,
                    )
                )
            elif kind == "part":
                db.add(CollectionObject(accession_number=f"2026.020.{kind}.a", title="Child Part", parent_object_id=o.id, created_at=future))
            elif kind == "list":
                lst = ObjectList(name=f"List {kind}")
                db.add(lst)
                db.flush()
                db.add(ListItem(list_id=lst.id, object_id=o.id, added_at=future))
            db.commit()
            assert [x_obj.id for x_obj in find_objects_edited_since_import(db, j.id)] == [o.id]


def test_import_date_order_mdy_and_dmy(client: TestClient, app_instance) -> None:
    _bootstrap_admin(client, app_instance)

    # MDY: 03/04/2025 -> March 4, 2025
    xlsx_mdy = _make_xlsx_bytes(
        [
            ["Accession #", "Title", "Accession date"],
            ["2026.030.001", "US Date Item", "03/04/2025"],
        ]
    )
    u1 = client.post(
        "/settings/import/upload",
        files={"file": ("mdy.xlsx", xlsx_mdy, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    t1 = u1.headers["location"].split("/settings/import/")[1].split("/")[0]
    client.get(f"/settings/import/{t1}/map")
    client.post(
        f"/settings/import/{t1}/map",
        data={
            "col_0": "core:accession_number",
            "col_1": "core:title",
            "col_2": "core:accession_date",
            "date_format": "mdy",
        },
    )
    assert client.post(f"/settings/import/{t1}/commit", data={"mode": "skip"}).status_code == 303

    # DMY: 03/04/2025 -> April 3, 2025; 25/04/2025 -> April 25, 2025
    xlsx_dmy = _make_xlsx_bytes(
        [
            ["Accession #", "Title", "Accession date"],
            ["2026.030.002", "UK Date Item A", "03/04/2025"],
            ["2026.030.003", "UK Date Item B", "25/04/2025"],
        ]
    )
    u2 = client.post(
        "/settings/import/upload",
        files={"file": ("dmy.xlsx", xlsx_dmy, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    t2 = u2.headers["location"].split("/settings/import/")[1].split("/")[0]
    client.get(f"/settings/import/{t2}/map")
    client.post(
        f"/settings/import/{t2}/map",
        data={
            "col_0": "core:accession_number",
            "col_1": "core:title",
            "col_2": "core:accession_date",
            "date_format": "dmy",
        },
    )
    assert client.post(f"/settings/import/{t2}/commit", data={"mode": "skip"}).status_code == 303

    with app_instance.state.session_factory() as db:
        o1 = db.execute(select(CollectionObject).where(CollectionObject.accession_number == "2026.030.001")).scalar_one()
        o2 = db.execute(select(CollectionObject).where(CollectionObject.accession_number == "2026.030.002")).scalar_one()
        o3 = db.execute(select(CollectionObject).where(CollectionObject.accession_number == "2026.030.003")).scalar_one()
        assert o1.accession_date.isoformat() == "2025-03-04"
        assert o2.accession_date.isoformat() == "2025-04-03"
        assert o3.accession_date.isoformat() == "2025-04-25"


def test_scheduled_backup_error_banner_dismiss_and_auto_clear(client: TestClient, app_instance) -> None:
    _bootstrap_admin(client, app_instance)
    record_scheduled_backup_error(app_instance.state.session_factory, OSError("Backup drive disconnected"))

    # Admin sees warning on / and /settings/backup
    home_admin = client.get("/")
    assert "Backup drive disconnected" in home_admin.text
    bkp_page = client.get("/settings/backup")
    assert "Backup drive disconnected" in bkp_page.text

    # Non-admin does NOT see the admin warning banner
    with TestClient(app_instance, follow_redirects=False) as staff:
        staff.post("/login", data={"username": "staff", "password": "staff-password-123"})
        assert "Backup drive disconnected" not in staff.get("/").text

    # Dismissing clears the warning
    assert client.post("/settings/backup/dismiss-error").status_code == 303
    assert "Backup drive disconnected" not in client.get("/").text

    # A subsequent successful backup also clears any recorded error automatically
    record_scheduled_backup_error(app_instance.state.session_factory, OSError("Disk full"))
    assert "Disk full" in client.get("/").text
    with app_instance.state.session_factory() as db:
        create_backup_to_folder(db, app_instance.state.config, user=None, trigger="scheduled")
    assert "Disk full" not in client.get("/").text


def test_restore_rolls_back_database_and_media_if_migration_fails(client: TestClient, app_instance) -> None:
    _bootstrap_admin(client, app_instance)

    r1 = client.post("/objects/new", data={"accession_number": "2026.040.001", "title": "Original Backup Title"})
    oid = int(r1.headers["location"].split("/objects/")[1].split("?")[0])
    img_buf = io.BytesIO()
    Image.new("RGB", (80, 80), color=(20, 120, 40)).save(img_buf, format="PNG")
    client.post(f"/objects/{oid}/images", files={"file": ("orig.png", img_buf.getvalue(), "image/png")})

    with app_instance.state.session_factory() as db:
        bkp = create_backup_to_folder(db, app_instance.state.config, user=None, trigger="manual_folder")
        assert bkp.archive_path is not None

    # Mutate live DB and add a second object after the backup
    client.post("/objects/new", data={"accession_number": "2026.040.002", "title": "Post-Backup Live Object"})

    def _failing_migrations(_cfg) -> None:
        raise RuntimeError("Simulated migration boom")

    try:
        restore_from_backup_archive(
            archive_path=bkp.archive_path,
            archive_filename=bkp.filename,
            config=app_instance.state.config,
            engine=app_instance.state.engine,
            session_factory=app_instance.state.session_factory,
            run_migrations_fn=_failing_migrations,
            actor_username="admin",
        )
        assert False, "Expected restore_from_backup_archive to re-raise migration failure"
    except RuntimeError as exc:
        assert "Simulated migration boom" in str(exc)

    # Both the post-backup DB row and the original media must still be intact!
    with app_instance.state.session_factory() as db:
        accs = {o.accession_number for o in db.execute(select(CollectionObject)).scalars().all()}
        assert accs == {"2026.040.001", "2026.040.002"}
        im = db.execute(select(ObjectImage).where(ObjectImage.object_id == oid)).scalar_one()
        assert (app_instance.state.config.media_dir / im.file_path).is_file()


def test_csv_formula_neutralization_preserves_plain_numbers(client: TestClient, app_instance) -> None:
    _bootstrap_admin(client, app_instance)
    assert sanitize_csv_cell("=CMD|'/C calc'!A0") == "'=CMD|'/C calc'!A0"
    assert sanitize_csv_cell("+1+1") == "'+1+1"
    assert sanitize_csv_cell("-@SUM(A1)") == "'-@SUM(A1)"
    assert sanitize_csv_cell("@SUM(1,2)") == "'@SUM(1,2)"
    assert sanitize_csv_cell("-500") == "-500"
    assert sanitize_csv_cell("-12.5") == "-12.5"
    assert sanitize_csv_cell("42") == "42"

    client.post("/objects/new", data={"accession_number": "2026.050.001", "title": "=HYPERLINK(\"http://x\")"})
    client.post("/objects/new", data={"accession_number": "2026.050.002", "title": "-500"})

    with app_instance.state.session_factory() as db:
        csv_bytes = export_collection_csv(db, full_collection=True)
    rows = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig"))))
    by_acc = {r["Object / Job #"]: r["Title"] for r in rows}
    assert by_acc["2026.050.001"] == "'=HYPERLINK(\"http://x\")"
    assert by_acc["2026.050.002"] == "-500"

    report_csv = "".join(stream_report_csv(["=Hdr"], iter([["+evil"], ["-500"]])))
    assert report_csv.splitlines()[0] == "'=Hdr"
    assert report_csv.splitlines()[1] == "'+evil"
    assert report_csv.splitlines()[2] == "-500"

    err_csv = build_error_report_csv([ValidationIssue(2, "=ACC", "Title", "error", "@bad")]).decode("utf-8-sig")
    err_rows = list(csv.DictReader(io.StringIO(err_csv)))
    assert err_rows[0]["accession_number"] == "'=ACC"
    assert err_rows[0]["message"] == "'@bad"


def test_bulk_edit_tojson_escapes_script_tag(client: TestClient, app_instance) -> None:
    _bootstrap_admin(client, app_instance)
    r = client.post("/objects/new", data={"accession_number": "2026.060.001", "title": "Bulk Item"})
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])
    client.post(
        f"/objects/{oid}/custom-fields",
        data={
            "label": "Danger Choice",
            "field_type": "choice",
            "choices_raw": "Safe, </script><script>alert(1)</script>",
        },
    )

    page = client.get(f"/objects/bulk-edit?ids={oid}")
    assert page.status_code == 200
    assert "</script><script>alert(1)</script>" not in page.text
    marker = "const _BULK_FIELD_META = "
    idx = page.text.index(marker)
    raw_json_line = page.text[idx + len(marker) :].splitlines()[0].rstrip(";")
    parsed = json.loads(raw_json_line)
    assert any(
        "</script><script>alert(1)</script>" in meta.get("options", [])
        for meta in parsed.values()
    )
