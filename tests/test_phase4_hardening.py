"""Phase 4 hardening tests: duplicate mappings, safe undo after later edits, audit trail, export safety, staging purge."""

from __future__ import annotations

import io
import os
import time

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import select

from app.models import AuditLog, CollectionObject, ImportJob
from app.services.import_service import purge_stale_import_sessions


def _setup(client: TestClient) -> None:
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Riverside Archive",
            "admin_username": "admin",
            "admin_display_name": "Ada Registrar",
            "admin_password": "admin-password-123",
            "enable_exhibitions": "true",
            "backup_frequency": "manual",
        },
    )
    assert resp.status_code == 303


def _xlsx(rows: list[list[object]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _upload(client: TestClient, rows: list[list[object]], name: str = "batch.xlsx") -> str:
    up = client.post(
        "/settings/import/upload",
        files={"file": (name, _xlsx(rows), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert up.status_code == 303
    return up.headers["location"].split("/settings/import/")[1].split("/")[0]


def test_two_columns_mapped_to_same_field_is_an_error(client: TestClient) -> None:
    _setup(client)
    token = _upload(client, [["Acc", "Name", "Title"], ["A.1", "One", "Uno"]])
    client.get(f"/settings/import/{token}/map")
    client.post(
        f"/settings/import/{token}/map",
        data={"col_0": "core:accession_number", "col_1": "core:title", "col_2": "core:title"},
    )
    page = client.get(f"/settings/import/{token}/validate")
    assert "are mapped to" in page.text
    blocked = client.post(f"/settings/import/{token}/commit", data={"mode": "skip"})
    assert "err=" in blocked.headers["location"]


def test_import_writes_object_audit_and_undo_refuses_to_discard_later_edits(
    client: TestClient, app_instance
) -> None:
    _setup(client)
    token = _upload(client, [["Accession #", "Title"], ["2030.1.1", "Imported Lantern"]])
    client.get(f"/settings/import/{token}/map")
    client.post(f"/settings/import/{token}/map", data={"col_0": "core:accession_number", "col_1": "core:title"})
    assert client.post(f"/settings/import/{token}/commit", data={"mode": "skip"}).status_code == 303

    with app_instance.state.session_factory() as db:
        obj = db.execute(select(CollectionObject).where(CollectionObject.accession_number == "2030.1.1")).scalar_one()
        oid = obj.id
        job_id = db.execute(select(ImportJob.id)).scalar_one()
        audit = db.execute(
            select(AuditLog).where(AuditLog.entity_type == "object", AuditLog.entity_id == str(oid))
        ).scalars().all()
        assert any("spreadsheet import" in a.summary for a in audit)

    # Someone edits the imported object afterwards (bumps version)
    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, oid)
        assert obj is not None
        obj.title = "Lantern (curator corrected)"
        obj.version += 1
        db.commit()

    hub = client.get("/settings/import-export")
    assert "edited since import" in hub.text

    refused = client.post(f"/settings/import/jobs/{job_id}/undo")
    assert "err=" in refused.headers["location"]
    with app_instance.state.session_factory() as db:
        assert db.get(CollectionObject, oid) is not None
        assert db.get(ImportJob, job_id).status == "committed"

    forced = client.post(f"/settings/import/jobs/{job_id}/undo", data={"confirm_discard_edits": "true"})
    assert forced.headers["location"].endswith("msg=undone")
    with app_instance.state.session_factory() as db:
        assert db.get(CollectionObject, oid) is None
        assert db.get(ImportJob, job_id).status == "undone"

    # SQLite may reuse the deleted id: a brand-new object must not inherit the old object's history
    r = client.post("/objects/new", data={"accession_number": "2030.9.9", "title": "Fresh Record"})
    new_oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])
    history = client.get(f"/objects/{new_oid}?tab=history").text
    assert "Deleted by undo" not in history
    assert "Imported Lantern" not in history


def test_xlsx_export_keeps_equals_sign_values_as_text(client: TestClient) -> None:
    _setup(client)
    r = client.post("/objects/new", data={"accession_number": "F.1", "title": "=SUM(1,2)"})
    assert r.status_code == 303
    xlsx = client.get("/settings/export?format=xlsx&export_scope=full")
    ws = load_workbook(io.BytesIO(xlsx.content)).active
    assert ws is not None
    headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
    title_col = headers.index("Title") + 1
    assert ws.cell(row=2, column=title_col).value == "=SUM(1,2)"
    assert ws.cell(row=2, column=title_col).data_type == "s"


def test_view_export_with_search_text(client: TestClient) -> None:
    _setup(client)
    client.post("/objects/new", data={"accession_number": "S.1", "title": "Indigo Quilt"})
    client.post("/objects/new", data={"accession_number": "S.2", "title": "Brass Lamp"})
    resp = client.get("/settings/export?format=csv&export_scope=view&view=all&q=indigo")
    text = resp.content.decode("utf-8-sig")
    assert "Indigo Quilt" in text
    assert "Brass Lamp" not in text


def test_stale_staging_files_are_purged(app_instance) -> None:
    config = app_instance.state.config
    stage = config.data_dir / "imports_staging"
    stage.mkdir(parents=True, exist_ok=True)
    old = stage / "0123456789abcdef.csv"
    old.write_text("a,b\n1,2\n")
    fresh = stage / "fedcba9876543210.csv"
    fresh.write_text("a,b\n")
    past = time.time() - 3 * 24 * 3600
    os.utime(old, (past, past))
    assert purge_stale_import_sessions(config) == 1
    assert not old.exists() and fresh.exists()
