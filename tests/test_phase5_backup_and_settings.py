"""Phase 5 tests: Backup, scheduled backup & retention, restore round-trip, and all Admin Settings sections."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from app.models import (
    AuditLog,
    CollectionObject,
    CustomFieldDefinition,
    Exhibition,
    Loan,
    LoanDocument,
    Location,
    ObjectDocument,
    ObjectImage,
    User,
)
from app.services.backup_service import BackupScheduler, run_scheduled_backup_if_due


def _png_bytes(color: tuple[int, int, int] = (45, 106, 79)) -> bytes:
    img = Image.new("RGB", (320, 240), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _bootstrap(client: TestClient, *, enable_loans: bool = True) -> None:
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Harborview Historical Museum",
            "admin_username": "admin",
            "admin_display_name": "Ada Registrar",
            "admin_password": "admin-password-123",
            "enable_exhibitions": "true",
            "enable_loans": "true" if enable_loans else "",
            "backup_frequency": "daily",
        },
    )
    assert resp.status_code == 303


def test_non_admin_blocked_from_all_settings_endpoints(client: TestClient, app_instance) -> None:
    _bootstrap(client)

    # Admin creates a regular user via Settings -> Users & permissions
    create_resp = client.post(
        "/settings/users/create",
        data={
            "username": "volunteer1",
            "display_name": "Sam Volunteer",
            "email": "sam@museum.local",
            "role": "user",
            "password": "volunteer-password-123",
        },
    )
    assert create_resp.status_code == 303

    with TestClient(app_instance, follow_redirects=False) as staff:
        assert (
            staff.post(
                "/login",
                data={"username": "volunteer1", "password": "volunteer-password-123"},
            ).status_code
            == 303
        )
        # Gear icon hidden on main page
        home = staff.get("/")
        assert 'href="/settings"' not in home.text

        # Every Settings GET/POST endpoint returns 403 Forbidden
        for path in (
            "/settings",
            "/settings/users",
            "/settings/fields",
            "/settings/features",
            "/settings/backup",
            "/settings/backup/download",
            "/settings/import-export",
        ):
            assert staff.get(path).status_code == 403

        assert staff.post("/settings/general", data={"institution_name": "Hacked"}).status_code == 403
        assert staff.post("/settings/features/loans/toggle", data={"enabled": "false"}).status_code == 403
        assert staff.post("/settings/backup/run-folder").status_code == 403


def test_backup_download_and_restore_roundtrip_with_hidden_modules_and_media(
    client: TestClient, app_instance
) -> None:
    _bootstrap(client, enable_loans=True)

    # 1. Create object + image + thumbnail + PDF document
    r = client.post(
        "/objects/new",
        data={
            "accession_number": "1924.010.001",
            "title": "Original Harbor Compass",
            "medium": "Brass, glass",
            "status": "On loan",
        },
    )
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])

    assert (
        client.post(
            f"/objects/{oid}/images",
            files={"file": ("compass.png", _png_bytes(), "image/png")},
            data={"caption": "Top view", "make_primary": "true"},
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/objects/{oid}/documents",
            files={"file": ("deed.pdf", b"%PDF-1.4 deed of gift bytes", "application/pdf")},
            data={"title": "1924 Deed of Gift", "doc_type": "Deed of gift"},
        ).status_code
        == 303
    )

    # 2. Create an exhibition and a loan with attached loan paperwork, then HIDE Loans
    exh_resp = client.post(
        "/exhibitions/new",
        data={"name": "Maritime Navigation 2027", "venue": "East Gallery", "start_with": "selected", "selected_ids": str(oid)},
    )
    assert exh_resp.status_code == 303

    loan_resp = client.post(
        "/loans/new",
        data={
            "loan_number": "L-2026-019",
            "direction": "outgoing",
            "counterparty_name": "Coastal Maritime Center",
            "status": "returned",
            "start_with": "selected",
            "selected_ids": str(oid),
        },
    )
    assert loan_resp.status_code == 303
    loan_id = int(loan_resp.headers["location"].split("/loans/")[1].split("?")[0])

    assert (
        client.post(
            f"/loans/{loan_id}/documents",
            files={"file": ("agreement.pdf", b"%PDF-1.4 signed loan agreement", "application/pdf")},
            data={"title": "Signed Loan Agreement"},
        ).status_code
        == 303
    )

    # Hide Loans module BEFORE taking backup (Rule 6: backups include hidden modules)
    assert (
        client.post("/settings/features/loans/toggle", data={"enabled": "false"}).status_code == 303
    )

    # 3. Download one-click backup archive (.zip)
    dl = client.get("/settings/backup/download")
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "application/zip"
    backup_bytes = dl.content

    with zipfile.ZipFile(io.BytesIO(backup_bytes), "r") as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "collections.db" in names
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["includes_hidden_modules"] is True
        assert manifest["counts"]["objects"] == 1
        assert manifest["counts"]["exhibitions"] == 1
        assert manifest["counts"]["loans"] == 1
        assert len(manifest["media_files"]) == 4  # image + thumb + object doc + loan doc

    # Footer now shows last backup timestamp instead of "Not yet run"
    bkp_page = client.get("/settings/backup")
    assert "Not yet run" not in bkp_page.text

    # 4. Mutate live data heavily: rename object, delete image, add spurious object
    with app_instance.state.session_factory() as db:
        img = db.execute(select(ObjectImage).where(ObjectImage.object_id == oid)).scalar_one()
        orig_img_rel = img.file_path
        orig_thumb_rel = img.thumb_path

    assert client.post(f"/objects/{oid}/images/1/delete").status_code == 303
    assert not (app_instance.state.config.media_dir / orig_img_rel).exists()

    assert (
        client.post(
            f"/objects/{oid}/edit",
            data={"version": "1", "accession_number": "1924.010.001", "title": "CORRUPTED TITLE", "status": "In storage"},
        ).status_code
        == 303
    )
    assert (
        client.post(
            "/objects/new",
            data={"accession_number": "9999.999.999", "title": "Spurious Post-Backup Object"},
        ).status_code
        == 303
    )

    # 5. Restore validation checks: wrong confirmation phrase and corrupted checksum are rejected
    bad_confirm = client.post(
        "/settings/backup/restore",
        files={"file": ("backup.zip", backup_bytes, "application/zip")},
        data={"confirm_text": "nope"},
    )
    assert "err=" in bad_confirm.headers["location"]

    # Tamper with collections.db inside a copy of the zip so SHA-256 fails
    tampered_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(backup_bytes), "r") as src_z, zipfile.ZipFile(tampered_buf, "w") as dst_z:
        for item in src_z.infolist():
            raw = src_z.read(item.filename)
            if item.filename == "collections.db":
                raw = raw[:-16] + b"CORRUPTED_BYTES!"
            dst_z.writestr(item, raw)

    bad_zip_resp = client.post(
        "/settings/backup/restore",
        files={"file": ("tampered.zip", tampered_buf.getvalue(), "application/zip")},
        data={"confirm_text": "RESTORE"},
    )
    assert "checksum+mismatch" in bad_zip_resp.headers["location"].lower()

    # 6. Execute valid Restore!
    restore_resp = client.post(
        "/settings/backup/restore",
        files={"file": ("harbor_backup.zip", backup_bytes, "application/zip")},
        data={"confirm_text": "RESTORE"},
    )
    assert restore_resp.status_code == 303
    assert restore_resp.headers["location"] == "/settings/backup?msg=restored"

    # Pre-restore safety backup was automatically written to backups_dir
    safety_files = list(app_instance.state.config.backups_dir.glob("collections_safety_pre_restore_*.zip"))
    assert len(safety_files) == 1

    # Verify exact DB and disk media state recovered (including hidden loan & loan document!)
    with app_instance.state.session_factory() as db:
        objs = list(db.execute(select(CollectionObject)).scalars().all())
        assert len(objs) == 1
        assert objs[0].title == "Original Harbor Compass"
        assert objs[0].status == "On loan"

        restored_img = db.execute(select(ObjectImage)).scalar_one()
        restored_doc = db.execute(select(ObjectDocument)).scalar_one()
        restored_loan = db.execute(select(Loan)).scalar_one()
        restored_loan_doc = db.execute(select(LoanDocument)).scalar_one()
        restored_exh = db.execute(select(Exhibition)).scalar_one()

        assert restored_exh.name == "Maritime Navigation 2027"
        assert restored_loan.loan_number == "L-2026-019"
        assert (app_instance.state.config.media_dir / restored_img.file_path).is_file()
        assert (app_instance.state.config.media_dir / restored_img.thumb_path).is_file()
        assert (app_instance.state.config.media_dir / restored_doc.file_path).is_file()
        assert (app_instance.state.config.media_dir / restored_loan_doc.file_path).is_file()

        restore_log = db.execute(
            select(AuditLog).where(AuditLog.entity_type == "backup", AuditLog.action == "restore")
        ).scalar_one_or_none()
        assert restore_log is not None


def test_scheduled_backups_daily_weekly_and_retention_pruning(
    client: TestClient, app_instance, tmp_path: Path
) -> None:
    _bootstrap(client)
    custom_bkp_dir = tmp_path / "auto_backups"

    sched_resp = client.post(
        "/settings/backup/schedule",
        data={
            "backup_frequency": "daily",
            "backup_dir": str(custom_bkp_dir),
            "backup_retention_count": "2",
        },
    )
    assert sched_resp.status_code == 303
    assert custom_bkp_dir.is_dir()

    sf = app_instance.state.session_factory
    cfg = app_instance.state.config
    t0 = datetime(2026, 12, 13, 8, 0, tzinfo=timezone.utc)

    # First run: due immediately (no prior auto backup)
    b1 = run_scheduled_backup_if_due(sf, cfg, now=t0)
    assert b1 is not None and b1.archive_path is not None and b1.archive_path.is_file()

    # 3 hours later: not due for daily schedule
    assert run_scheduled_backup_if_due(sf, cfg, now=t0 + timedelta(hours=3)) is None

    # 25 hours later: due -> creates 2nd archive
    b2 = run_scheduled_backup_if_due(sf, cfg, now=t0 + timedelta(hours=25))
    assert b2 is not None

    # 50 hours later: due -> creates 3rd archive AND prunes 1st archive (retention=2)
    b3 = run_scheduled_backup_if_due(sf, cfg, now=t0 + timedelta(hours=50))
    assert b3 is not None

    kept = sorted(p.name for p in custom_bkp_dir.glob("collections_backup_*.zip"))
    assert len(kept) == 2
    assert b1.filename not in kept
    assert b2.filename in kept and b3.filename in kept

    # Switch to weekly: 3 days after b3 is NOT due; 8 days after b3 IS due
    client.post(
        "/settings/backup/schedule",
        data={"backup_frequency": "weekly", "backup_dir": str(custom_bkp_dir), "backup_retention_count": "2"},
    )
    assert run_scheduled_backup_if_due(sf, cfg, now=t0 + timedelta(hours=50, days=3)) is None
    b4 = run_scheduled_backup_if_due(sf, cfg, now=t0 + timedelta(hours=50, days=8))
    assert b4 is not None

    # Switch to manual: never due even 30 days later
    client.post(
        "/settings/backup/schedule",
        data={"backup_frequency": "manual", "backup_dir": str(custom_bkp_dir), "backup_retention_count": "2"},
    )
    assert run_scheduled_backup_if_due(sf, cfg, now=t0 + timedelta(days=40)) is None

    # Verify BackupScheduler background thread starts and stops cleanly
    sched = BackupScheduler(sf, cfg, check_interval_seconds=0.2)
    sched.start()
    sched.stop(timeout=2.0)


def test_features_toggle_overdue_loan_acknowledgment_audit_and_erase_with_backup(
    client: TestClient, app_instance
) -> None:
    _bootstrap(client, enable_loans=True)

    r = client.post(
        "/objects/new",
        data={"accession_number": "1950.002.001", "title": "Silver Tea Service", "status": "On loan"},
    )
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])

    # Create an active overdue loan (past due date)
    past_due = "2024-01-15"
    loan_resp = client.post(
        "/loans/new",
        data={
            "loan_number": "L-2024-001",
            "direction": "outgoing",
            "counterparty_name": "County Library",
            "end_date": past_due,
            "status": "active",
            "start_with": "selected",
            "selected_ids": str(oid),
        },
    )
    assert loan_resp.status_code == 303

    feat_page = client.get("/settings/features")
    assert feat_page.status_code == 200
    assert "1 active loan (1 overdue)" in feat_page.text
    assert "Objects and Recent" in feat_page.text

    # Turning off Loans WITHOUT acknowledgment is blocked when active/overdue loans exist (Rule 4)
    unacked = client.post("/settings/features/loans/toggle", data={"enabled": "false"})
    assert "err=" in unacked.headers["location"]
    assert 'href="/loans"' in client.get("/").text

    # Turning off Loans WITH acknowledgment succeeds, logs audit, hides tab, preserves "On loan" status
    acked = client.post(
        "/settings/features/loans/toggle",
        data={"enabled": "false", "acknowledge_warnings": "true"},
    )
    assert acked.headers["location"].endswith("msg=feature_toggled")
    assert 'href="/loans"' not in client.get("/").text

    with app_instance.state.session_factory() as db:
        obj = db.get(CollectionObject, oid)
        assert obj is not None and obj.status == "On loan"
        assert db.execute(select(Loan)).scalar_one_or_none() is not None
        toggle_log = db.execute(
            select(AuditLog).where(
                AuditLog.entity_type == "feature_flag",
                AuditLog.entity_id == "loans",
                AuditLog.action == "toggle",
            )
        ).scalars().first()
        assert toggle_log is not None and "admin" in toggle_log.summary

    # Turn Loans back on -> loan data returns intact
    client.post("/settings/features/loans/toggle", data={"enabled": "true"})
    assert "County Library" in client.get("/loans").text

    # Advanced Erase: wrong typed confirmation is rejected
    bad_erase = client.post("/settings/features/loans/erase", data={"confirmation_text": "erase loans"})
    assert "err=" in bad_erase.headers["location"]

    # Exact typed confirmation ERASE LOANS creates automatic safety backup first, then erases loan rows
    ok_erase = client.post("/settings/features/loans/erase", data={"confirmation_text": "ERASE LOANS"})
    assert ok_erase.headers["location"].endswith("msg=module_erased")

    safety_zips = list(app_instance.state.config.backups_dir.glob("collections_safety_pre_erase_loans_*.zip"))
    assert len(safety_zips) == 1

    with app_instance.state.session_factory() as db:
        assert db.execute(select(Loan)).scalars().all() == []
        obj_after = db.get(CollectionObject, oid)
        assert obj_after is not None and obj_after.status == "On loan"


def test_users_lockout_guards_session_revocation_and_password_reset(
    client: TestClient, app_instance
) -> None:
    _bootstrap(client)

    with app_instance.state.session_factory() as db:
        admin_user = db.execute(select(User).where(User.username == "admin")).scalar_one()
        admin_id = admin_user.id

    # Admin cannot deactivate or demote themselves (sole active admin guard)
    demote_self = client.post(
        f"/settings/users/{admin_id}/update",
        data={"display_name": "Ada", "role": "user", "is_active": "true"},
    )
    assert "err=" in demote_self.headers["location"]

    deactivate_self = client.post(
        f"/settings/users/{admin_id}/update",
        data={"display_name": "Ada", "role": "admin"},
    )
    assert "err=" in deactivate_self.headers["location"]

    # Create staff user, log in, then test password reset & deactivation session revocation
    client.post(
        "/settings/users/create",
        data={"username": "curator2", "display_name": "Pat Curator", "role": "user", "password": "initial-pass-123"},
    )
    with app_instance.state.session_factory() as db:
        u2 = db.execute(select(User).where(User.username == "curator2")).scalar_one()
        u2_id = u2.id

    with TestClient(app_instance, follow_redirects=False) as c2:
        assert c2.post("/login", data={"username": "curator2", "password": "initial-pass-123"}).status_code == 303
        assert c2.get("/").status_code == 200

        # Admin resets curator2's password -> c2's existing session is immediately revoked
        assert (
            client.post(
                f"/settings/users/{u2_id}/reset-password",
                data={"new_password": "new-secure-pass-456"},
            ).status_code
            == 303
        )
        assert c2.get("/").status_code == 303  # redirected to /login

        # Log back in with new password, then admin deactivates curator2
        assert c2.post("/login", data={"username": "curator2", "password": "new-secure-pass-456"}).status_code == 303
        assert c2.get("/").status_code == 200

        client.post(
            f"/settings/users/{u2_id}/update",
            data={"display_name": "Pat Curator", "role": "user"},  # is_active omitted => False
        )
        assert c2.get("/").status_code == 303
        assert c2.post("/login", data={"username": "curator2", "password": "new-secure-pass-456"}).status_code == 401


def test_custom_fields_columns_and_location_hierarchy_management(
    client: TestClient, app_instance
) -> None:
    _bootstrap(client)
    client.post("/objects/new", data={"accession_number": "2026.001.001", "title": "Painted Wooden Bowl"})

    # Custom fields: create 2 fields, show one in table, reorder, update choices, delete
    client.post(
        "/settings/fields/custom/create",
        data={
            "label": "Acquisition Source",
            "field_type": "choice",
            "choices_raw": "Gift, Purchase",
            "show_in_table": "true",
        },
    )
    client.post(
        "/settings/fields/custom/create",
        data={"label": "Conservation Priority", "field_type": "number"},
    )

    home = client.get("/")
    assert "Acquisition Source" in home.text

    with app_instance.state.session_factory() as db:
        defs = list(db.execute(select(CustomFieldDefinition).order_by(CustomFieldDefinition.sort_order)).scalars().all())
        first_id, second_id = defs[0].id, defs[1].id

    client.post(f"/settings/fields/custom/{second_id}/reorder", data={"direction": "up"})
    client.post(
        f"/settings/fields/custom/{first_id}/update",
        data={"label": "Acquisition Method", "choices_raw": "Gift, Purchase, Bequest", "show_in_table": "true"},
    )
    assert "Acquisition Method" in client.get("/").text

    client.post(f"/settings/fields/custom/{second_id}/delete")
    with app_instance.state.session_factory() as db:
        assert db.get(CustomFieldDefinition, second_id) is None

    # Locations: create nested Building -> Vault, rename parent -> child full_path updates recursively
    client.post("/settings/fields/locations/create", data={"name": "Main Building"})
    with app_instance.state.session_factory() as db:
        parent_loc = db.execute(select(Location).where(Location.name == "Main Building")).scalar_one()
        parent_id = parent_loc.id

    client.post(
        "/settings/fields/locations/create",
        data={"name": "Vault A", "parent_id": str(parent_id), "notes": "Climate controlled"},
    )
    client.post("/settings/fields/locations/create", data={"name": "Temporary Crate"})

    with app_instance.state.session_factory() as db:
        child_loc = db.execute(select(Location).where(Location.name == "Vault A")).scalar_one()
        temp_loc = db.execute(select(Location).where(Location.name == "Temporary Crate")).scalar_one()
        child_id, temp_id = child_loc.id, temp_loc.id

    # Rename parent -> child path updates to "Historic Annex > Vault A"
    client.post(
        f"/settings/fields/locations/{parent_id}/update",
        data={"name": "Historic Annex", "parent_id": "", "is_active": "true"},
    )
    with app_instance.state.session_factory() as db:
        refreshed_child = db.get(Location, child_id)
        assert refreshed_child is not None
        assert refreshed_child.full_path == "Historic Annex > Vault A"

    # Deleting parent while it still has child_loc is blocked
    blocked_parent_del = client.post(f"/settings/fields/locations/{parent_id}/delete")
    assert "err=" in blocked_parent_del.headers["location"]

    # Deleting unused Temporary Crate succeeds
    ok_temp_del = client.post(f"/settings/fields/locations/{temp_id}/delete")
    assert ok_temp_del.headers["location"].endswith("msg=location_deleted")


def test_general_network_qr_https_cert_and_allowed_hosts_enforcement(
    client: TestClient, app_instance
) -> None:
    _bootstrap(client)

    gen = client.get("/settings")
    assert gen.status_code == 200
    assert "<svg" in gen.text  # locally rendered inline QR SVG
    assert "Connect other computers" in gen.text

    # Save LAN + HTTPS + Port + Allowed Hosts -> auto-generates cert.pem & key.pem
    save_resp = client.post(
        "/settings/general",
        data={
            "institution_name": "Harborview Maritime Archive",
            "lan_enabled": "true",
            "port": "8443",
            "https_enabled": "true",
            "allowed_hosts": "archive.local, 192.168.50.10",
        },
    )
    assert save_resp.status_code == 303
    assert "msg=general_restart" in save_resp.headers["location"]

    certs_folder = app_instance.state.config.data_dir / "certs"
    assert (certs_folder / "cert.pem").is_file()
    assert (certs_folder / "key.pem").is_file()

    updated_gen = client.get("/settings")
    assert "https://127.0.0.1:8443" in updated_gen.text
    assert "Local TLS certificate ready:" in updated_gen.text

    # Allowed-hosts middleware: permitted host works, unlisted external host is rejected with 400
    assert client.get("/login", headers={"Host": "archive.local:8443"}).status_code in (200, 303)
    assert client.get("/login", headers={"Host": "untrusted.example.org"}).status_code == 400

    # Cross-origin POST with untrusted Origin header is rejected with 400
    assert (
        client.post(
            "/logout",
            headers={"Host": "archive.local", "Origin": "https://evil.example.org"},
        ).status_code
        == 400
    )


def test_backup_page_renders_folder_picker_dialog(client: TestClient) -> None:
    _bootstrap(client)
    resp = client.get("/settings/backup")
    assert resp.status_code == 200
    assert 'id="folder-picker-dialog"' in resp.text
    assert 'id="folder-restore-dialog"' in resp.text
    assert "function openFolderPicker" in resp.text
    assert "function openFolderRestoreModal" in resp.text
    assert "/settings/fs/browse" in resp.text


def test_restore_directly_from_saved_folder_backup(client: TestClient, app_instance) -> None:
    _bootstrap(client)

    # Create an object, then trigger a backup to the backup folder
    r_obj = client.post(
        "/objects/new",
        data={"accession_number": "2026.900.1", "title": "Folder Restore Vase", "status": "In storage"},
        follow_redirects=False,
    )
    assert r_obj.status_code == 303
    obj_id = int(r_obj.headers["location"].split("?")[0].rstrip("/").split("/")[-1])

    r_bkp = client.post("/settings/backup/run-folder", follow_redirects=False)
    assert r_bkp.status_code == 303

    backups = sorted(app_instance.state.config.backups_dir.glob("collections_backup_*.zip"))
    assert backups
    bkp_name = backups[-1].name

    # Verify the Backup page renders a direct Restore button for the saved archive
    page = client.get("/settings/backup")
    assert page.status_code == 200
    assert f'data-filename="{bkp_name}"' in page.text

    # Delete the object after the backup
    with app_instance.state.session_factory() as db:
        from app.models import CollectionObject

        obj = db.get(CollectionObject, obj_id)
        assert obj is not None
        db.delete(obj)
        db.commit()

    # Confirmation guard blocks missing/wrong confirmation text
    bad = client.post(
        f"/settings/backup/files/{bkp_name}/restore",
        data={"confirm_text": "nope"},
        follow_redirects=False,
    )
    assert bad.status_code == 303
    assert "err=" in bad.headers["location"]

    # Valid RESTORE restores directly from the local archive without uploading
    ok = client.post(
        f"/settings/backup/files/{bkp_name}/restore",
        data={"confirm_text": "RESTORE"},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert ok.headers["location"] == "/settings/backup?msg=restored"

    with app_instance.state.session_factory() as db:
        from app.models import CollectionObject

        restored = db.get(CollectionObject, obj_id)
        assert restored is not None
        assert restored.title == "Folder Restore Vase"


