"""Regression tests for the second batch of security and data-integrity fixes."""

from __future__ import annotations

import http.server
import io
import json
import sqlite3
import threading
from pathlib import Path

from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image
from sqlalchemy import create_engine, select

import run as run_module
from app.main import create_app
from app.models import CollectionObject, Loan, LoanObject, ObjectImage, User
from app.security import hash_password
from app.services.media_service import audit_existing_image_files
from migrations.versions.c3d4e5f6a7b8_repair_stale_object_date_years import (
    repair_stale_object_date_years,
)


def _make_gif_polyglot() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (10, 10), color=(10, 120, 80)).save(buf, format="GIF")
    return buf.getvalue() + b"\n<script>alert('xss')</script>"


def _make_xlsx_bytes(rows: list[list[object]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _bootstrap(client: TestClient, app_instance) -> None:
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Oakridge Historical Society",
            "admin_username": "admin",
            "admin_display_name": "Ada Registrar",
            "admin_password": "admin-password-123",
            "enable_loans": "true",
            "enable_condition_reports": "true",
            "enable_exhibitions": "true",
            "backup_frequency": "daily",
        },
    )
    assert resp.status_code == 303
    with app_instance.state.session_factory() as db:
        db.add(
            User(
                username="editor",
                display_name="Ed Editor",
                password_hash=hash_password("editor-password-123"),
                role="user",
                is_active=True,
            )
        )
        db.commit()


def test_polyglot_image_upload_uses_detected_format_and_hardens_media_headers(
    client: TestClient, app_instance, tmp_path: Path, caplog
) -> None:
    _bootstrap(client, app_instance)
    r = client.post("/objects/new", data={"accession_number": "2026.100.001", "title": "XSS Guard"})
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])

    # Upload a GIF+script polyglot disguised as x.html with text/html Content-Type
    poly = _make_gif_polyglot()
    up = client.post(
        f"/objects/{oid}/images",
        files={"file": ("x.html", poly, "text/html")},
    )
    assert up.status_code == 303

    with app_instance.state.session_factory() as db:
        im = db.execute(select(ObjectImage).where(ObjectImage.object_id == oid)).scalar_one()
        assert im.file_path.endswith(".gif")
        assert ".html" not in im.file_path
        assert im.mime_type == "image/gif"
        saved_rel = im.file_path

    fetched = client.get(f"/media/{saved_rel}")
    assert fetched.status_code == 200
    assert fetched.headers["content-type"].startswith("image/gif")
    assert "sandbox" in fetched.headers.get("content-security-policy", "")

    # Verify legacy non-image file in media/images/ is flagged on audit & served neutralized
    legacy = app_instance.state.config.images_dir / "legacy_bad.html"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(poly)
    with caplog.at_level("WARNING"):
        flagged = audit_existing_image_files(app_instance.state.config)
    assert legacy in flagged
    assert "legacy_bad.html" in caplog.text

    legacy_resp = client.get("/media/images/legacy_bad.html")
    assert legacy_resp.status_code == 200
    assert legacy_resp.headers["content-type"].startswith("application/octet-stream")
    assert "attachment" in legacy_resp.headers.get("content-disposition", "")
    assert "sandbox" in legacy_resp.headers.get("content-security-policy", "")

    # Spreadsheet image import with a .html-named GIF also stores as .gif
    photo_dir = tmp_path / "import_imgs"
    photo_dir.mkdir()
    (photo_dir / "disguised.html").write_bytes(poly)
    xlsx = _make_xlsx_bytes([["Accession #", "Title", "Photo"], ["2026.100.002", "Imported Poly", "disguised.html"]])
    iu = client.post(
        "/settings/import/upload",
        files={"file": ("img.xlsx", xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    tok = iu.headers["location"].split("/settings/import/")[1].split("/")[0]
    client.get(f"/settings/import/{tok}/map")
    client.post(
        f"/settings/import/{tok}/map",
        data={
            "col_0": "core:accession_number",
            "col_1": "core:title",
            "col_2": "special:image_filenames",
            "image_folder": str(photo_dir),
        },
    )
    assert client.post(f"/settings/import/{tok}/commit", data={"mode": "skip"}).status_code == 303
    with app_instance.state.session_factory() as db:
        o2 = db.execute(select(CollectionObject).where(CollectionObject.accession_number == "2026.100.002")).scalar_one()
        im2 = db.execute(select(ObjectImage).where(ObjectImage.object_id == o2.id)).scalar_one()
        assert im2.file_path.endswith(".gif")
        assert im2.mime_type == "image/gif"


def test_date_recalculation_on_edit_bulk_edit_and_migration_repair(
    client: TestClient, app_instance, tmp_path: Path
) -> None:
    _bootstrap(client, app_instance)
    r = client.post(
        "/objects/new",
        data={"accession_number": "2026.101.001", "title": "Dated Clock", "date_display": "1850"},
    )
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])
    with app_instance.state.session_factory() as db:
        o = db.get(CollectionObject, oid)
        assert o is not None and o.date_start == 1850 and o.date_end == 1850

    # Edit date_display from 1850 -> 1920 without explicit date_start/date_end fields
    assert (
        client.post(
            f"/objects/{oid}/edit",
            data={"version": "1", "accession_number": "2026.101.001", "title": "Dated Clock", "date_display": "1920"},
        ).status_code
        == 303
    )
    with app_instance.state.session_factory() as db:
        o = db.get(CollectionObject, oid)
        assert o is not None and o.date_start == 1920 and o.date_end == 1920

    # Clear date_display -> clears date_start/date_end
    assert (
        client.post(
            f"/objects/{oid}/edit",
            data={"version": "2", "accession_number": "2026.101.001", "title": "Dated Clock", "date_display": ""},
        ).status_code
        == 303
    )
    with app_instance.state.session_factory() as db:
        o = db.get(CollectionObject, oid)
        assert o is not None and o.date_start is None and o.date_end is None

    # Bulk edit date_display to "1880-1885" and undo
    prev = client.post(
        "/objects/bulk-edit/preview",
        data={"selected_ids": str(oid), "action": "set_field", "field": "date_display", "new_value": "1880-1885"},
    )
    assert prev.status_code == 200
    applied = client.post(
        "/objects/bulk-edit/apply",
        data={
            "selected_ids": str(oid),
            "version_map_json": json.dumps({str(oid): 3}),
            "action": "set_field",
            "field": "date_display",
            "new_value": "1880-1885",
        },
    )
    assert applied.status_code == 200
    with app_instance.state.session_factory() as db:
        o = db.get(CollectionObject, oid)
        assert o is not None and o.date_start == 1880 and o.date_end == 1885
        from app.models import AuditLog

        log = db.execute(select(AuditLog).where(AuditLog.action == "bulk_update")).scalar_one()
        batch_id = log.batch_id

    assert client.post(f"/objects/bulk-edit/undo/{batch_id}").status_code == 303
    with app_instance.state.session_factory() as db:
        o = db.get(CollectionObject, oid)
        assert o is not None and o.date_display is None and o.date_start is None and o.date_end is None

    # Directly test migration repair helper:
    # - numeric date_display "1920" with stale (1850, 1850) -> repaired to (1920, 1920)
    # - non-numeric "Victorian era" with deliberate (1837, 1901) -> preserved
    # - non-numeric "Undated" whose audit log shows stale prior "1850" -> cleared
    db_file = tmp_path / "repair_test.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        "CREATE TABLE objects (id INTEGER PRIMARY KEY, date_display TEXT, date_start INTEGER, date_end INTEGER)"
    )
    conn.execute(
        "CREATE TABLE audit_logs (entity_type TEXT, entity_id TEXT, changes_json TEXT)"
    )
    conn.executemany(
        "INSERT INTO objects (id, date_display, date_start, date_end) VALUES (?, ?, ?, ?)",
        [
            (1, "1920", 1850, 1850),
            (2, "Victorian era", 1837, 1901),
            (3, "Undated", 1850, 1850),
        ],
    )
    conn.execute(
        "INSERT INTO audit_logs VALUES ('object', '3', ?)",
        (json.dumps({"date_display": {"old": "1850", "new": "Undated"}}),),
    )
    conn.commit()
    conn.close()

    eng = create_engine(f"sqlite:///{db_file}")
    with eng.begin() as sa_conn:
        changed = repair_stale_object_date_years(sa_conn)
        assert changed == 2
        rows = dict(
            (r[0], (r[1], r[2], r[3]))
            for r in sa_conn.exec_driver_sql("SELECT id, date_display, date_start, date_end FROM objects").fetchall()
        )
    eng.dispose()
    assert rows[1] == ("1920", 1920, 1920)
    assert rows[2] == ("Victorian era", 1837, 1901)
    assert rows[3] == ("Undated", None, None)


def test_backdated_condition_report_and_latest_only_checks_and_ics(
    client: TestClient, app_instance
) -> None:
    _bootstrap(client, app_instance)
    r = client.post("/objects/new", data={"accession_number": "2026.102.001", "title": "Chair"})
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])

    # Log 2026 "Good" with next check in 2027-06-01
    assert (
        client.post(
            f"/objects/{oid}/condition-reports/new",
            data={
                "checked_date": "2026-06-01",
                "overall_condition": "Good",
                "next_check_date": "2027-06-01",
                "needs_conservation": "false",
            },
        ).status_code
        == 303
    )

    # Log backdated 2015 "Poor" with needs_conservation=true and next_check_date=2016-01-01
    assert (
        client.post(
            f"/objects/{oid}/condition-reports/new",
            data={
                "checked_date": "2015-01-01",
                "overall_condition": "Poor",
                "next_check_date": "2016-01-01",
                "needs_conservation": "true",
            },
        ).status_code
        == 303
    )

    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, oid)
        assert obj is not None
        assert obj.condition == "Good"
        assert obj.needs_conservation is False

    checks_page = client.get("/condition-checks")
    assert "2027-06-01" in checks_page.text
    assert "2016-01-01" not in checks_page.text

    ics = client.get("/condition-checks/export.ics")
    assert ics.status_code == 200
    assert "20270601" in ics.text
    assert "20160101" not in ics.text

    # Newer report with NO next_check_date clears the object from both upcoming list and .ics
    assert (
        client.post(
            f"/objects/{oid}/condition-reports/new",
            data={
                "checked_date": "2026-12-01",
                "overall_condition": "Excellent",
                "next_check_date": "",
            },
        ).status_code
        == 303
    )
    checks_after = client.get("/condition-checks")
    assert "2027-06-01" not in checks_after.text
    ics_after = client.get("/condition-checks/export.ics")
    assert "20270601" not in ics_after.text


def test_deaccession_permissions_enforced_in_services(client: TestClient, app_instance) -> None:
    _bootstrap(client, app_instance)
    r = client.post("/objects/new", data={"accession_number": "2026.103.001", "title": "Protected Vessel"})
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])

    with TestClient(app_instance, follow_redirects=False) as ed:
        assert ed.post("/login", data={"username": "editor", "password": "editor-password-123"}).status_code == 303

        # Cannot create directly as Deaccessioned
        cr = ed.post(
            "/objects/new",
            data={"accession_number": "2026.103.002", "title": "Bypass", "status": "Deaccessioned"},
        )
        assert cr.status_code == 400

        # Cannot edit status to Deaccessioned
        er = ed.post(
            f"/objects/{oid}/edit",
            data={"version": "1", "accession_number": "2026.103.001", "title": "Protected Vessel", "status": "Deaccessioned"},
        )
        assert er.status_code == 400

        # Cannot inline-change status to Deaccessioned (case-insensitive)
        sr = ed.post(f"/objects/{oid}/status", data={"status": "deaccessioned"})
        assert sr.status_code == 303 and "err=" in sr.headers["location"]

        # Cannot bulk-edit set_field or find_replace to Deaccessioned
        bp = ed.post(
            "/objects/bulk-edit/preview",
            data={"selected_ids": str(oid), "action": "set_field", "field": "status", "new_value": "Deaccessioned"},
        )
        assert bp.status_code == 400
        ba = ed.post(
            "/objects/bulk-edit/apply",
            data={
                "selected_ids": str(oid),
                "version_map_json": json.dumps({str(oid): 1}),
                "action": "find_replace",
                "field": "status",
                "find_text": "In storage",
                "replace_text": "Deaccessioned",
            },
        )
        assert ba.status_code == 400

        with app_instance.state.session_factory() as db:
            assert db.get(CollectionObject, oid).status == "In storage"

    # Admin properly deaccessions the object
    assert (
        client.post(
            f"/objects/{oid}/deaccession",
            data={"confirmation_text": "DEACCESSION", "reason": "Transferred"},
        ).status_code
        == 303
    )

    # Editor cannot reverse Deaccessioned status back to active
    with TestClient(app_instance, follow_redirects=False) as ed:
        ed.post("/login", data={"username": "editor", "password": "editor-password-123"})
        rev_edit = ed.post(
            f"/objects/{oid}/edit",
            data={"version": "2", "accession_number": "2026.103.001", "title": "Protected Vessel", "status": "In storage"},
        )
        assert rev_edit.status_code == 400
        rev_inline = ed.post(f"/objects/{oid}/status", data={"status": "In storage"})
        assert rev_inline.status_code == 303 and "err=" in rev_inline.headers["location"]
        rev_bulk = ed.post(
            "/objects/bulk-edit/apply",
            data={
                "selected_ids": str(oid),
                "version_map_json": json.dumps({str(oid): 2}),
                "action": "set_field",
                "field": "status",
                "new_value": "In storage",
            },
        )
        assert rev_bulk.status_code == 400

    # Admin CAN restore from Deaccessioned
    assert client.post(f"/settings/deaccessioned/{oid}/restore").status_code == 303
    with app_instance.state.session_factory() as db:
        assert db.get(CollectionObject, oid).status == "In storage"


def test_active_loan_blocks_object_deletion(client: TestClient, app_instance) -> None:
    _bootstrap(client, app_instance)
    r = client.post("/objects/new", data={"accession_number": "2026.104.001", "title": "Loaned Painting"})
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])

    with app_instance.state.session_factory() as db:
        loan = Loan(
            loan_number="L-2026-099",
            direction="outgoing",
            counterparty_name="City Gallery",
            status="active",
        )
        db.add(loan)
        db.flush()
        db.add(LoanObject(loan_id=loan.id, object_id=oid))
        db.commit()
        loan_id = loan.id

    blocked = client.post(f"/objects/{oid}/delete", data={"confirm_accession": "2026.104.001"})
    assert blocked.status_code == 303
    assert "L-2026-099" in blocked.headers["location"]

    with app_instance.state.session_factory() as db:
        assert db.get(CollectionObject, oid) is not None
        assert db.execute(select(LoanObject).where(LoanObject.loan_id == loan_id)).scalar_one_or_none() is not None
        # Mark loan returned -> deletion is now allowed
        loan_row = db.get(Loan, loan_id)
        loan_row.status = "returned"
        db.commit()

    allowed = client.post(f"/objects/{oid}/delete", data={"confirm_accession": "2026.104.001"})
    assert allowed.status_code == 303
    assert "msg=deleted" in allowed.headers["location"]
    with app_instance.state.session_factory() as db:
        assert db.get(CollectionObject, oid) is None


def test_demo_mode_blocks_real_export_and_import_routes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("COLLECTIONS_DEMO_MODE", "true")
    demo_app = create_app(data_dir=tmp_path / "demo_b2", auto_migrate=True, enable_scheduler=False)
    with TestClient(demo_app, base_url="http://demo.example.org") as c:
        c.post("/login/demo", data={"role": "admin"}, follow_redirects=False)
        assert c.get("/settings/export?format=csv").status_code == 403
        assert c.post("/settings/import/upload", files={"file": ("a.csv", b"a,b\n1,2\n", "text/csv")}).status_code == 403
        assert c.post("/settings/import/jobs/1/undo").status_code == 403
        hub = c.get("/settings/import-export")
        assert hub.status_code == 200
        assert "Demo Mode" in hub.text


def test_run_probe_local_port_distinguishes_free_shoebox_and_other() -> None:
    # Free ephemeral port
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    free_port = s.getsockname()[1]
    s.close()
    assert run_module._probe_local_port(free_port) == "free"

    # Non-Shoebox HTTP server
    class _OtherHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        def log_message(self, *args):
            pass

    other_srv = http.server.HTTPServer(("127.0.0.1", 0), _OtherHandler)
    other_port = other_srv.server_address[1]
    t1 = threading.Thread(target=other_srv.serve_forever, daemon=True)
    t1.start()
    try:
        assert run_module._probe_local_port(other_port) == "other"
    finally:
        other_srv.shutdown()
        other_srv.server_close()

    # Shoebox /health server
    class _ShoeboxHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"status":"ok","app":"shoebox"}')
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):
            pass

    sb_srv = http.server.HTTPServer(("127.0.0.1", 0), _ShoeboxHandler)
    sb_port = sb_srv.server_address[1]
    t2 = threading.Thread(target=sb_srv.serve_forever, daemon=True)
    t2.start()
    try:
        assert run_module._probe_local_port(sb_port) == "shoebox"
    finally:
        sb_srv.shutdown()
        sb_srv.server_close()


def test_search_escapes_like_wildcards(client: TestClient, app_instance) -> None:
    _bootstrap(client, app_instance)
    client.post("/objects/new", data={"accession_number": "2026_01", "title": "Underscore Item", "medium": "100% wool"})
    client.post("/objects/new", data={"accession_number": "2026X01", "title": "Wildcard Trap", "medium": "1000 wool"})

    r_under = client.get("/?q=2026_01")
    assert "Underscore Item" in r_under.text
    assert "Wildcard Trap" not in r_under.text

    r_pct = client.get('/?q="100%25+wool"')
    assert "Underscore Item" in r_pct.text
    assert "Wildcard Trap" not in r_pct.text
