"""Regression tests for the third full-codebase audit round."""

from __future__ import annotations

import asyncio
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image
from sqlalchemy import select

from app.main import create_app
from app.models import (
    CollectionObject,
    CustomFieldDefinition,
    Loan,
    LoanObject,
    User,
    UserSession,
    Vocabulary,
    VocabularyTerm,
)
from app.security import LoginRateLimiter, hash_password
from app.services.media_service import read_upload_bounded
from app.services.network_service import is_request_host_and_origin_allowed
from app.services.vocabulary_service import CONTROLLED_OBJECT_FIELDS


def _make_xlsx_bytes(rows: list[list[object]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _bootstrap(client: TestClient, app_instance, *, enable_vocab: bool = True) -> None:
    data = {
        "institution_name": "Audit Test Museum",
        "admin_username": "AdminUser",
        "admin_display_name": "Ada Admin",
        "admin_password": "admin-password-123",
        "enable_exhibitions": "true",
        "enable_loans": "true",
        "enable_accessions": "true",
        "enable_condition_reports": "true",
        "backup_frequency": "daily",
    }
    if enable_vocab:
        data["enable_vocabularies"] = "true"
    assert client.post("/setup", data=data, follow_redirects=False).status_code == 303
    with app_instance.state.session_factory() as db:
        db.add(
            User(
                username="viewer1",
                display_name="View Only",
                password_hash=hash_password("viewer-password-123"),
                role="viewer",
                is_active=True,
            )
        )
        db.commit()


def test_csrf_origin_null_cross_port_and_referer_enforcement(tmp_path: Path, monkeypatch) -> None:
    # Unit checks on helper
    ok, _ = is_request_host_and_origin_allowed(
        method="POST",
        host_header="sean-hp-envy:8001",
        origin_header="null",
        allowed_hosts_raw="",
    )
    assert ok is False

    ok_cross_port, _ = is_request_host_and_origin_allowed(
        method="POST",
        host_header="sean-hp-envy:8001",
        origin_header="http://sean-hp-envy:3004",
        allowed_hosts_raw="",
    )
    assert ok_cross_port is False

    ok_same_port, _ = is_request_host_and_origin_allowed(
        method="POST",
        host_header="sean-hp-envy:8001",
        origin_header="http://sean-hp-envy:8001",
        allowed_hosts_raw="",
    )
    assert ok_same_port is True

    ok_ref_cross, _ = is_request_host_and_origin_allowed(
        method="POST",
        host_header="sean-hp-envy:8001",
        origin_header=None,
        referer_header="http://sean-hp-envy:3004/page",
        allowed_hosts_raw="",
    )
    assert ok_ref_cross is False

    ok_https_proxy, _ = is_request_host_and_origin_allowed(
        method="POST",
        host_header="demo.example.org",
        origin_header="https://demo.example.org",
        allowed_hosts_raw="",
        request_scheme="https",
        enforce_host_allowlist=False,
    )
    assert ok_https_proxy is True

    ok_downgrade, _ = is_request_host_and_origin_allowed(
        method="POST",
        host_header="demo.example.org",
        origin_header="http://demo.example.org",
        allowed_hosts_raw="",
        request_scheme="https",
        enforce_host_allowlist=False,
    )
    assert ok_downgrade is False

    # Integration check in demo mode: Origin: null and cross-port Origin must be blocked
    monkeypatch.setenv("COLLECTIONS_DEMO_MODE", "true")
    demo_app = create_app(data_dir=tmp_path / "demo_csrf", auto_migrate=True, enable_scheduler=False)
    with TestClient(demo_app, base_url="http://demo.example.org:8001") as c:
        assert c.post("/login/demo", data={"role": "admin"}, headers={"Origin": "null"}).status_code == 400
        assert (
            c.post(
                "/login/demo",
                data={"role": "admin"},
                headers={"Origin": "http://demo.example.org:3004"},
            ).status_code
            == 400
        )


def test_open_redirect_guard_on_return_to(client: TestClient, app_instance) -> None:
    _bootstrap(client, app_instance)
    r = client.post("/objects/new", data={"accession_number": "2026.200.001", "title": "Redirect Item"})
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])

    # Protocol-relative and backslash return_to fall back to safe local URL
    r_list = client.post(
        "/objects/lists/add",
        data={"object_ids": str(oid), "new_list_name": "Safe List", "return_to": "//evil.example.com"},
    )
    assert r_list.status_code == 303
    assert r_list.headers["location"].startswith("/?view=list:")

    r_del = client.post(
        f"/objects/{oid}/delete",
        data={"confirm_accession": "WRONG", "return_to": "/\\evil.example.com"},
    )
    assert r_del.status_code == 303
    assert r_del.headers["location"].startswith(f"/objects/{oid}?")


def test_bounded_upload_and_decompression_bomb_handling(client: TestClient, app_instance, monkeypatch) -> None:
    class _FakeUpload:
        def __init__(self, payload: bytes) -> None:
            self._buf = io.BytesIO(payload)

        async def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

    # read_upload_bounded stops immediately when exceeding limit
    try:
        asyncio.run(read_upload_bounded(_FakeUpload(b"x" * (2 * 1024 * 1024 + 10)), 2 * 1024 * 1024, label="Image"))
        assert False, "Expected ValueError on oversized upload"
    except ValueError as exc:
        assert "2 MB" in str(exc)

    _bootstrap(client, app_instance)
    r = client.post("/objects/new", data={"accession_number": "2026.201.001", "title": "Bomb Test"})
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])

    png_buf = io.BytesIO()
    Image.new("RGB", (40, 40), color=(10, 20, 30)).save(png_buf, format="PNG")

    def _boom_open(*_args, **_kwargs):
        raise Image.DecompressionBombError("Too many pixels")

    monkeypatch.setattr(Image, "open", _boom_open)
    resp = client.post(
        f"/objects/{oid}/images",
        files={"file": ("huge.png", png_buf.getvalue(), "image/png")},
    )
    assert resp.status_code == 303
    assert "pixel+limit" in resp.headers["location"]


def test_case_insensitive_login_rate_limiter_session_pruning_and_admin_self_reset(
    client: TestClient, app_instance
) -> None:
    _bootstrap(client, app_instance)

    # Per-IP rate limit blocks after 25 failures across distinct usernames
    limiter = LoginRateLimiter(max_attempts=8, max_ip_attempts=25, window_seconds=300)
    for i in range(25):
        limiter.record_failure(f"10.0.0.9:user{i}", ip="10.0.0.9")
    assert limiter.is_blocked("10.0.0.9:brandnewuser", ip="10.0.0.9") is True

    # Seed an expired session row; logging in should prune it
    with app_instance.state.session_factory() as db:
        admin = db.execute(select(User).where(User.username == "AdminUser")).scalar_one()
        admin_id = admin.id
        db.add(
            UserSession(
                id="expired-session-hash-test",
                user_id=admin_id,
                created_at=datetime.now(timezone.utc) - timedelta(days=30),
                expires_at=datetime.now(timezone.utc) - timedelta(days=1),
            )
        )
        db.commit()

    # Case-insensitive login: AdminUser logs in as adminuser
    with TestClient(app_instance, follow_redirects=False) as c1, TestClient(
        app_instance, follow_redirects=False
    ) as c2:
        assert c1.post("/login", data={"username": "adminuser", "password": "admin-password-123"}).status_code == 303
        assert c2.post("/login", data={"username": "ADMINUSER", "password": "admin-password-123"}).status_code == 303

        with app_instance.state.session_factory() as db:
            assert db.get(UserSession, "expired-session-hash-test") is None

        # Admin resetting their own password from Settings -> Users revokes c2 and keeps c1 signed in
        rr = c1.post(
            f"/settings/users/{admin_id}/reset-password",
            data={"new_password": "new-admin-password-456"},
        )
        assert rr.status_code == 303
        assert c1.get("/").status_code == 200
        assert c2.get("/").status_code == 303


def test_strict_vocabulary_enforcement_and_custom_field_delete_unlink(
    client: TestClient, app_instance
) -> None:
    _bootstrap(client, app_instance, enable_vocab=True)
    # System workflow field 'status' is excluded from controllable vocabulary fields
    assert all(k != "status" for k, _, _ in CONTROLLED_OBJECT_FIELDS)

    # Seed default vocabs
    assert client.get("/vocabularies").status_code == 200
    with app_instance.state.session_factory() as db:
        ot_vocab = db.execute(select(Vocabulary).where(Vocabulary.vocab_key == "object_type")).scalar_one()
        vid = ot_vocab.id

    # Seed a legacy object with an unapproved object_type before switching to strict
    r_leg = client.post(
        "/objects/new",
        data={"accession_number": "2026.202.000", "title": "Legacy Item", "object_type": "LegacyThing"},
    )
    leg_id = int(r_leg.headers["location"].split("/objects/")[1].split("?")[0])

    # Add approved term "Quilt" with synonym "bedcover" and switch vocabulary to strict mode
    assert (
        client.post(
            f"/vocabularies/{vid}/terms",
            data={"term": "Quilt", "synonyms": "bedcover"},
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/vocabularies/{vid}/edit",
            data={"name": "Object Types", "target_field": "object_type", "mode": "strict"},
        ).status_code
        == 303
    )

    # Creating with synonym "bedcover" auto-normalizes to canonical "Quilt"
    r_ok = client.post(
        "/objects/new",
        data={"accession_number": "2026.202.001", "title": "Norm Quilt", "object_type": "bedcover"},
    )
    assert r_ok.status_code == 303
    oid = int(r_ok.headers["location"].split("/objects/")[1].split("?")[0])
    with app_instance.state.session_factory() as db:
        assert db.get(CollectionObject, oid).object_type == "Quilt"

    # Creating / editing / bulk editing with unapproved term is rejected
    r_bad_create = client.post(
        "/objects/new",
        data={"accession_number": "2026.202.002", "title": "Bad", "object_type": "Spaceship"},
    )
    assert r_bad_create.status_code == 400
    assert "strict vocabulary" in r_bad_create.text.lower()

    r_bad_bulk = client.post(
        "/objects/bulk-edit/apply",
        data={
            "selected_ids": str(oid),
            "version_map_json": json.dumps({str(oid): 1}),
            "action": "set_field",
            "field": "object_type",
            "new_value": "Spaceship",
        },
    )
    assert r_bad_bulk.status_code == 400

    # Unrelated edit on legacy object succeeds when object_type wasn't changed
    r_leg_edit = client.post(
        f"/objects/{leg_id}/edit",
        data={
            "version": "1",
            "accession_number": "2026.202.000",
            "title": "Legacy Item Renamed",
            "object_type": "LegacyThing",
        },
    )
    assert r_leg_edit.status_code == 303

    # Spreadsheet import rejects unapproved strict-vocab values
    xlsx = _make_xlsx_bytes(
        [
            ["Accession #", "Title", "Object type"],
            ["2026.202.003", "Bad Import", "Spaceship"],
        ]
    )
    iu = client.post(
        "/settings/import/upload",
        files={"file": ("strict.xlsx", xlsx, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    tok = iu.headers["location"].split("/settings/import/")[1].split("/")[0]
    client.get(f"/settings/import/{tok}/map")
    client.post(
        f"/settings/import/{tok}/map",
        data={"col_0": "core:accession_number", "col_1": "core:title", "col_2": "core:object_type"},
    )
    val_page = client.get(f"/settings/import/{tok}/validate")
    assert "Spaceship" in val_page.text and "strict vocabulary" in val_page.text.lower()

    # Deleting a custom field linked to a vocabulary unlinks target_field -> None
    assert (
        client.post(
            "/vocabularies/new",
            data={"name": "Rail Line", "create_custom_field": "true", "mode": "suggested"},
        ).status_code
        == 303
    )
    with app_instance.state.session_factory() as db:
        cf = db.execute(select(CustomFieldDefinition).where(CustomFieldDefinition.label == "Rail Line")).scalar_one()
        rv = db.execute(select(Vocabulary).where(Vocabulary.name == "Rail Line")).scalar_one()
        assert rv.target_field == f"custom:{cf.id}"
        cf_id, rv_id = cf.id, rv.id
        assert db.execute(select(VocabularyTerm).where(VocabularyTerm.vocabulary_id == rv_id)).first() is None

    assert client.post(f"/settings/fields/custom/{cf_id}/delete").status_code == 303
    with app_instance.state.session_factory() as db:
        assert db.get(Vocabulary, rv_id).target_field is None


def test_disabled_accessions_post_routes_return_404(client: TestClient, app_instance) -> None:
    _bootstrap(client, app_instance)
    assert client.post("/settings/features/accessions/toggle", data={"enabled": "false"}).status_code == 303
    for path in (
        "/accessions/1/objects/add",
        "/accessions/1/objects/new",
        "/accessions/1/add-object",
        "/accessions/1/remove-object/1",
        "/accessions/1/delete",
    ):
        assert client.post(path, data={"object_id": "1", "accession_number": "X", "title": "T"}).status_code == 404


def test_feature_preset_blocks_hiding_active_loans_without_confirmation(client: TestClient, app_instance) -> None:
    _bootstrap(client, app_instance)
    with app_instance.state.session_factory() as db:
        loan = Loan(loan_number="L-2026-500", direction="outgoing", counterparty_name="Museum B", status="active")
        db.add(loan)
        db.flush()
        db.add(LoanObject(loan_id=loan.id, object_id=1)) if db.get(CollectionObject, 1) else None
        db.commit()

    blocked = client.post("/settings/features/preset/simple")
    assert blocked.status_code == 303
    assert "err=" in blocked.headers["location"]
    assert "active+loan" in blocked.headers["location"].lower()

    allowed = client.post("/settings/features/preset/simple", data={"acknowledge_warnings": "true"})
    assert allowed.status_code == 303
    assert "msg=preset_applied" in allowed.headers["location"]


def test_setup_wizard_preserves_presets_and_handles_unwritable_backup_dir(client: TestClient, tmp_path: Path) -> None:
    # Short password returns 400 and still renders preset cards
    r_short = client.post(
        "/setup",
        data={
            "institution_name": "Mini Museum",
            "admin_username": "admin",
            "admin_display_name": "Admin",
            "admin_password": "short",
        },
    )
    assert r_short.status_code == 400
    assert "Simple catalog" in r_short.text

    # Existing regular file passed as backup_dir triggers OSError -> 400 (not 500)
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    r_dir = client.post(
        "/setup",
        data={
            "institution_name": "Mini Museum",
            "admin_username": "admin",
            "admin_display_name": "Admin",
            "admin_password": "valid-password-123",
            "backup_dir": str(blocker),
        },
    )
    assert r_dir.status_code == 400
    assert "not writable" in r_dir.text.lower()


def test_demo_mode_reset_restores_clean_state(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("COLLECTIONS_DEMO_MODE", "true")
    demo_app = create_app(data_dir=tmp_path / "demo_reset", auto_migrate=True, enable_scheduler=False)
    with TestClient(demo_app, base_url="http://demo.example.org") as c:
        c.post("/login/demo", data={"role": "admin"}, follow_redirects=False)
        c.post("/objects/new", data={"accession_number": "VANDAL.999", "title": "Vandalized Record"})
        with demo_app.state.session_factory() as db:
            assert db.execute(select(CollectionObject).where(CollectionObject.accession_number == "VANDAL.999")).scalar_one_or_none() is not None

        demo_app.state.reset_demo()

        with demo_app.state.session_factory() as db:
            assert db.execute(select(CollectionObject).where(CollectionObject.accession_number == "VANDAL.999")).scalar_one_or_none() is None
            total = len(db.execute(select(CollectionObject)).scalars().all())
            assert total == 60
