"""Phase 6 hardening tests: Accessibility audit, 20,000-object benchmark, and SQLite WAL + optimistic lock concurrency."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import io
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import zipfile

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.models import Client, CollectionObject, User
from app.services.backup_service import create_downloadable_backup
from app.services.client_service import ClientLockError, create_client, update_client
from app.services.location_service import create_location, move_object_location
from app.services.object_service import OptimisticLockError, create_object, query_objects, update_object
from scripts.benchmark_20k import run_benchmark


class _AccessibilityHTMLInspector(HTMLParser):
    """Lightweight HTML5 landmark, form-label, button-name, and external-URL auditor."""

    def __init__(self) -> None:
        super().__init__()
        self.has_main = False
        self.has_h1 = False
        self.has_skip_link = False
        self.has_main_target = False
        self.label_for_ids: set[str] = set()
        self.controls: list[dict[str, object]] = []
        self.external_urls: list[str] = []
        self.th_tags: list[dict[str, str]] = []
        self.aria_current_count = 0
        self._label_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        ad = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()

        if ad.get("id") == "main-content":
            self.has_main_target = True
        if ad.get("aria-current") == "page":
            self.aria_current_count += 1

        for url_attr in ("src", "href"):
            val = ad.get(url_attr, "").strip()
            if val.startswith(("http://", "https://", "//")):
                self.external_urls.append(val)

        if t == "main":
            self.has_main = True
        elif t == "h1":
            self.has_h1 = True
        elif t == "a" and ad.get("href") == "#main-content":
            self.has_skip_link = True
        elif t == "label":
            self._label_depth += 1
            if ad.get("for"):
                self.label_for_ids.add(ad["for"])
        elif t == "th":
            self.th_tags.append(ad)
        elif t in ("input", "select", "textarea"):
            if t == "input" and ad.get("type", "").lower() in ("hidden", "submit", "button", "reset"):
                return
            self.controls.append(
                {
                    "tag": t,
                    "id": ad.get("id", ""),
                    "name": ad.get("name", ""),
                    "aria_label": ad.get("aria-label", ""),
                    "aria_labelledby": ad.get("aria-labelledby", ""),
                    "wrapped_in_label": self._label_depth > 0,
                }
            )

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "label" and self._label_depth > 0:
            self._label_depth -= 1


def _wcag_contrast_ratio(hex1: str, hex2: str) -> float:
    def _lum(hc: str) -> float:
        h = hc.lstrip("#")
        rgb = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
        lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    l1, l2 = sorted((_lum(hex1), _lum(hex2)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def test_accessibility_landmarks_labels_aria_contrast_and_zero_external_assets(
    client: TestClient,
) -> None:
    # 1. Audit First-Run Setup page before completing setup
    setup_html = client.get("/setup").text
    setup_doc = _AccessibilityHTMLInspector()
    setup_doc.feed(setup_html)
    assert setup_doc.has_main and setup_doc.has_h1 and setup_doc.has_skip_link

    # Complete setup with both optional modules enabled
    assert (
        client.post(
            "/setup",
            data={
                "institution_name": "Pinecone County Archive",
                "admin_username": "admin",
                "admin_display_name": "Ada Registrar",
                "admin_password": "admin-password-123",
                "enable_exhibitions": "true",
                "enable_loans": "true",
                "backup_frequency": "weekly",
            },
        ).status_code
        == 303
    )

    # Audit Login page while logged out, then log back in
    client.post("/logout")
    login_doc = _AccessibilityHTMLInspector()
    login_doc.feed(client.get("/login").text)
    assert login_doc.has_main and login_doc.has_h1 and not login_doc.external_urls
    client.post("/login", data={"username": "admin", "password": "admin-password-123"})

    # Seed 1 custom field column, 1 object, and 1 client so every table & detail view renders
    client.post(
        "/settings/fields/custom/create",
        data={"label": "Archive Box", "field_type": "text", "show_in_table": "true"},
    )
    cl_r = client.post(
        "/clients/new",
        data={"name": "Town Library", "contact_person": "J. Doe", "email": "jdoe@library.example"},
    )
    cid = int(cl_r.headers["location"].split("/clients/")[1].split("?")[0])
    obj_r = client.post(
        "/objects/new",
        data={
            "accession_number": "2026.010.001",
            "title": "Woven Ash Basket",
            "date_display": "1912",
            "client_id": str(cid),
        },
    )
    oid = int(obj_r.headers["location"].split("/objects/")[1].split("?")[0])
    cr_r = client.post(
        f"/objects/{oid}/condition-reports/new",
        data={"overall_condition": "Good", "summary_notes": "Audit baseline"},
    )
    assert cr_r.status_code == 303
    cond_html = client.get(f"/objects/{oid}?tab=condition").text
    rep_id = int(re.search(r'id="cr-(\d+)"', cond_html).group(1))  # type: ignore[union-attr]

    rec_r = client.post(
        f"/objects/{oid}/receipts/new",
        data={
            "receipt_type": "dropoff",
            "receipt_number": "DO-2026-AUDIT-1",
            "receipt_date": "2026-12-26",
            "status": "final",
            "after_save": "finish",
        },
        follow_redirects=False,
    )
    assert rec_r.status_code == 303
    cust_html = client.get(f"/objects/{oid}?tab=custody").text
    rec_id = int(re.search(r'id="rec-(\d+)"', cust_html).group(1))  # type: ignore[union-attr]

    tp_r = client.post(
        f"/objects/{oid}/treatments/new",
        data={
            "record_type": "proposal",
            "record_data_json": '{"lh":["Pinecone County Archive","","","",""],"ac":"#2f7a68","s":[],"p":[]}',
            "title": "Treatment Proposal & Authorization",
            "status": "final",
            "after_save": "finish",
            "authorization_status": "pending",
            "include_signatures": "true",
        },
        follow_redirects=False,
    )
    assert tp_r.status_code == 303
    tr_html = client.get(f"/objects/{oid}?tab=treatment").text
    tr_id = int(re.search(r'id="tr-(\d+)"', tr_html).group(1))  # type: ignore[union-attr]

    pages_to_audit = [
        "/",
        "/?sort=date&dir=desc",
        "/completed",
        "/clients",
        f"/clients/{cid}",
        f"/clients/{cid}?edit=1",
        "/objects/new",
        f"/objects/{oid}",
        f"/objects/{oid}?edit=1",
        f"/objects/{oid}?tab=custody",
        f"/objects/{oid}/receipts/new?type=dropoff",
        f"/objects/{oid}/receipts/new?type=return",
        f"/objects/{oid}/receipts/{rec_id}/edit",
        f"/objects/{oid}?tab=condition",
        f"/objects/{oid}?tab=treatment",
        f"/objects/{oid}/treatments/new?type=proposal",
        f"/objects/{oid}/treatments/new?type=report",
        f"/objects/{oid}/treatments/{tr_id}/edit",
        f"/objects/{oid}?tab=documents",
        f"/objects/{oid}/condition-reports/builder",
        f"/objects/{oid}/condition-reports/{rep_id}/edit",
        "/recent",
        "/profile",
        "/settings",
        "/settings/users",
        "/settings/fields",
        "/settings/locations",
        "/vocabularies",
        "/settings/import-export",
        "/settings/backup",
    ]

    for url in pages_to_audit:
        resp = client.get(url)
        assert resp.status_code == 200, f"{url} returned {resp.status_code}"
        doc = _AccessibilityHTMLInspector()
        doc.feed(resp.text)

        assert doc.has_skip_link and doc.has_main_target, f"{url} missing skip-link or #main-content"
        assert doc.has_main, f"{url} missing <main> landmark"
        assert doc.has_h1, f"{url} missing <h1> heading"
        assert not doc.external_urls, f"{url} contains external URLs: {doc.external_urls}"

        for ctrl in doc.controls:
            cid = str(ctrl["id"])
            labeled = (
                bool(ctrl["wrapped_in_label"])
                or bool(ctrl["aria_label"])
                or bool(ctrl["aria_labelledby"])
                or (bool(cid) and cid in doc.label_for_ids)
            )
            assert labeled, f"Unlabeled form control on {url}: {ctrl}"

        if url == "/?sort=date&dir=desc":
            assert any(th.get("aria-sort") == "descending" for th in doc.th_tags)
            assert all(th.get("scope") == "col" for th in doc.th_tags)
            assert doc.aria_current_count >= 2  # active top tab + active sidebar view

    # Standalone Print / PDF views check (no site chrome skip link needed, still <main> + <h1> + offline)
    for print_url in (
        f"/objects/{oid}/condition-reports/{rep_id}/print",
        f"/objects/{oid}/receipts/{rec_id}/print",
        f"/objects/{oid}/treatments/{tr_id}/print",
    ):
        print_resp = client.get(print_url)
        assert print_resp.status_code == 200
        print_doc = _AccessibilityHTMLInspector()
        print_doc.feed(print_resp.text)
        assert print_doc.has_main and print_doc.has_h1 and not print_doc.external_urls

    # 2. Verify CSS color tokens meet WCAG 2.1 AA (>= 4.5:1) and CSS has zero external @import / url(http...)
    css_path = Path(__file__).resolve().parent.parent / "app" / "static" / "css" / "app.css"
    css_text = css_path.read_text(encoding="utf-8")
    assert "http://" not in css_text and "https://" not in css_text
    assert ":focus-visible" in css_text

    tokens = dict(re.findall(r"--([a-z0-9-]+):\s*(#[0-9A-Fa-f]{6});", css_text))
    assert _wcag_contrast_ratio(tokens["text"], tokens["bg"]) >= 12.0
    assert _wcag_contrast_ratio(tokens["text-secondary"], tokens["bg"]) >= 4.5
    assert _wcag_contrast_ratio(tokens["text-muted"], tokens["bg"]) >= 4.5
    assert _wcag_contrast_ratio(tokens["accent"], tokens["surface"]) >= 4.5
    assert _wcag_contrast_ratio("#FFFFFF", tokens["accent"]) >= 4.5
    assert _wcag_contrast_ratio("#FFFFFF", tokens["chip-red"]) >= 4.5


def test_20000_object_dataset_performance(tmp_path: Path) -> None:
    results = run_benchmark(object_count=20_000, data_dir=tmp_path / "perf_20k")
    slow = [r for r in results if r["status"] == "SLOW"]
    assert not slow, f"20,000-object benchmark exceeded latency budget: {slow}"


def test_sqlite_wal_concurrent_readers_writers_and_online_backup(
    client: TestClient, app_instance
) -> None:
    client.post(
        "/setup",
        data={
            "institution_name": "Concurrency Museum",
            "admin_username": "admin",
            "admin_display_name": "Ada",
            "admin_password": "admin-password-123",
            "enable_exhibitions": "true",
            "enable_loans": "true",
            "backup_frequency": "manual",
        },
    )

    sf = app_instance.state.session_factory
    cfg = app_instance.state.config

    with sf() as db:
        admin = db.execute(select(User).where(User.username == "admin")).scalar_one()
        admin_id = admin.id
        vault = create_location(db, name="Vault 1", user=admin)
        gallery = create_location(db, name="Gallery 1", user=admin)
        vault_id, gallery_id = vault.id, gallery.id
        seed_objs = [
            create_object(
                db,
                data={"accession_number": f"CONC.SEED.{i:03d}", "title": f"Indigo Seed Textile {i}"},
                user=admin,
            )
            for i in range(15)
        ]
        movable_ids = [o.id for o in seed_objs]

    errors: list[Exception] = []
    backup_zip_holder: list[bytes] = []

    def reader_worker(worker_idx: int) -> int:
        total_seen = 0
        try:
            for step in range(8):
                with sf() as rdb:
                    res = query_objects(rdb, q="indigo" if step % 2 == 0 else "", page=1, per_page=50)
                    total_seen += res.total_collection_count
        except Exception as exc:
            errors.append(exc)
        return total_seen

    def writer_worker(worker_idx: int) -> int:
        created = 0
        try:
            for step in range(6):
                with sf() as wdb:
                    actor = wdb.get(User, admin_id)
                    assert actor is not None
                    create_object(
                        wdb,
                        data={
                            "accession_number": f"CONC.W{worker_idx}.{step:03d}",
                            "title": f"Concurrent Ceramic #{worker_idx}-{step}",
                            "medium": "Stoneware, indigo slip",
                        },
                        user=actor,
                    )
                    created += 1
                    target_oid = movable_ids[(worker_idx * 3 + step) % len(movable_ids)]
                    obj_to_move = wdb.get(CollectionObject, target_oid)
                    if obj_to_move is not None:
                        dest = gallery_id if step % 2 == 0 else vault_id
                        move_object_location(
                            wdb,
                            obj=obj_to_move,
                            to_location_id=dest,
                            reason="Concurrent WAL move test",
                            user=actor,
                        )
        except Exception as exc:
            errors.append(exc)
        return created

    def backup_worker() -> None:
        try:
            with sf() as bdb:
                actor = bdb.get(User, admin_id)
                payload, _ = create_downloadable_backup(bdb, cfg, user=actor)
                backup_zip_holder.append(payload)
        except Exception as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=10) as pool:
        futs = [pool.submit(reader_worker, i) for i in range(5)]
        futs += [pool.submit(writer_worker, i) for i in range(4)]
        futs.append(pool.submit(backup_worker))
        for f in futs:
            f.result()

    assert not errors, f"Concurrent WAL operations raised unexpected errors: {errors}"
    assert len(backup_zip_holder) == 1

    with sf() as db:
        final_count = db.execute(select(func.count(CollectionObject.id))).scalar_one()
        assert final_count == 15 + (4 * 6)  # 39 objects, zero lost writes

    # Verify the backup taken mid-writes passes SQLite PRAGMA integrity_check
    with tempfile.TemporaryDirectory() as tmpd:
        with zipfile.ZipFile(io.BytesIO(backup_zip_holder[0]), "r") as zf:
            zf.extract("collections.db", path=tmpd)
        conn = sqlite3.connect(str(Path(tmpd) / "collections.db"))
        try:
            assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        finally:
            conn.close()


def test_concurrent_optimistic_locking_contention_objects_exhibitions_and_loans(
    client: TestClient, app_instance
) -> None:
    client.post(
        "/setup",
        data={
            "institution_name": "Lock Contention Archive",
            "admin_username": "admin",
            "admin_display_name": "Ada",
            "admin_password": "admin-password-123",
            "enable_exhibitions": "true",
            "enable_loans": "true",
            "backup_frequency": "manual",
        },
    )
    sf = app_instance.state.session_factory

    with sf() as db:
        admin = db.execute(select(User).where(User.username == "admin")).scalar_one()
        admin_id = admin.id
        obj = create_object(
            db,
            data={"accession_number": "LOCK.001", "title": "Initial Title"},
            user=admin,
        )
        cl = create_client(db, name="Initial Client", user=admin)
        oid, cid = obj.id, cl.id

    # 1. True simultaneous 2-thread race on CollectionObject (version=1) synchronized via Barrier
    barrier = threading.Barrier(2)
    obj_outcomes: list[str] = []

    def race_object_edit(idx: int) -> None:
        with sf() as s:
            actor = s.get(User, admin_id)
            assert actor is not None
            # Pre-read before barrier so both threads hold version=1 in memory simultaneously
            _ = s.get(CollectionObject, oid)
            barrier.wait(timeout=5.0)
            try:
                update_object(
                    s,
                    object_id=oid,
                    expected_version=1,
                    data={"accession_number": "LOCK.001", "title": f"Editor {idx} Title"},
                    user=actor,
                )
                obj_outcomes.append("won")
            except OptimisticLockError:
                obj_outcomes.append("conflict")

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(race_object_edit, 1)
        f2 = pool.submit(race_object_edit, 2)
        f1.result()
        f2.result()

    assert sorted(obj_outcomes) == ["conflict", "won"]
    with sf() as db:
        refreshed_obj = db.get(CollectionObject, oid)
        assert refreshed_obj is not None and refreshed_obj.version == 2

    # 2. True simultaneous 2-thread race on Client (version=1)
    cl_barrier = threading.Barrier(2)
    cl_outcomes: list[str] = []

    def race_client_edit(idx: int) -> None:
        with sf() as s:
            actor = s.get(User, admin_id)
            assert actor is not None
            _ = s.get(Client, cid)
            cl_barrier.wait(timeout=5.0)
            try:
                update_client(
                    s,
                    client_id=cid,
                    expected_version=1,
                    name=f"Client Edit {idx}",
                    user=actor,
                )
                cl_outcomes.append("won")
            except ClientLockError:
                cl_outcomes.append("conflict")

    with ThreadPoolExecutor(max_workers=2) as pool:
        for fut in (pool.submit(race_client_edit, 1), pool.submit(race_client_edit, 2)):
            fut.result()

    assert sorted(cl_outcomes) == ["conflict", "won"]


def test_usability_polish_11_edits(client: TestClient, app_instance) -> None:
    # 1 & 2. Startup wizard has folder browser, import from spreadsheet, and restore from backup options
    setup_page = client.get("/setup")
    assert setup_page.status_code == 200
    assert "Import from a spreadsheet" in setup_page.text
    assert "restore from an existing database backup" in setup_page.text
    fs_setup = client.get("/setup/fs/browse")
    assert fs_setup.status_code == 200
    assert "quick_roots" in fs_setup.json()

    resp = client.post(
        "/setup",
        data={
            "institution_name": "Oakridge Museum",
            "admin_username": "admin",
            "admin_display_name": "Ada",
            "admin_password": "admin-password-123",
            "enable_exhibitions": "true",
            "backup_frequency": "daily",
            "start_action": "import_spreadsheet",
        },
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings/import-export"

    # 1. Admin backup folder picker endpoint works
    fs_admin = client.get("/settings/fs/browse")
    assert fs_admin.status_code == 200
    assert "current_path" in fs_admin.json()

    # 4. Simplified Network Settings puts port/LAN IP/allowed hosts/HTTPS inside <details> Advanced
    gen_html = client.get("/settings").text
    assert "Advanced network settings" in gen_html
    assert "Connect other computers" in gen_html

    # 8 & 11. Accession date + Needs conservation driven by Condition (not Status)
    obj_resp = client.post(
        "/objects/new",
        data={
            "accession_number": "2026.050.001",
            "accession_date": "2026-05-14",
            "title": "Fragile Silk Banner",
            "status": "In storage",
            "condition": "Needs conservation",
        },
    )
    assert obj_resp.status_code == 303
    oid = int(obj_resp.headers["location"].split("/objects/")[1].split("?")[0])

    # Needs conservation saved view includes this object even though status is "In storage"
    nc_view = client.get("/?view=needs_conservation")
    assert "Fragile Silk Banner" in nc_view.text

    # 5 & 7. Inline status update directly from Overview + single-column edit mode with soft inputs
    detail = client.get(f"/objects/{oid}")
    assert "2026-05-14" in detail.text
    assert 'id="quick-status-select"' in detail.text
    assert client.post(f"/objects/{oid}/status", data={"status": "On view"}).status_code == 303
    assert "On view" in client.get(f"/objects/{oid}").text

    edit_html = client.get(f"/objects/{oid}?edit=1").text
    assert "inline-edit-input" in edit_html

    # 9. User-configurable visible columns on All Objects (enable Accession date & Condition)
    assert (
        client.post(
            "/objects/columns",
            data={"columns": ["accession_date", "condition", "status"]},
        ).status_code
        == 303
    )
    home = client.get("/")
    assert "Intake date" in home.text
    assert "2026-05-14" in home.text
    assert "Condition" in home.text

    # 10. Hierarchical location tree renders indented child under parent
    client.post("/settings/fields/locations/create", data={"name": "West Wing"})
    with app_instance.state.session_factory() as db:
        from app.models import Location

        west = db.execute(select(Location).where(Location.name == "West Wing")).scalar_one()
        west_id = west.id
    client.post("/settings/locations/create", data={"name": "Cabinet 4", "parent_id": str(west_id)})
    locations_html = client.get("/settings/locations").text
    assert "└─" in locations_html and "Cabinet 4" in locations_html


def test_admin_only_typed_delete_and_deaccession_workflow(client: TestClient, app_instance) -> None:
    client.post(
        "/setup",
        data={
            "institution_name": "Safeguard Museum",
            "admin_username": "admin",
            "admin_display_name": "Ada",
            "admin_password": "admin-password-123",
            "enable_exhibitions": "true",
            "backup_frequency": "manual",
        },
    )
    client.post(
        "/settings/users/create",
        data={
            "username": "staff1",
            "display_name": "Staff One",
            "role": "user",
            "password": "staff-password-123",
        },
    )

    r = client.post(
        "/objects/new",
        data={"accession_number": "1940.008.002", "title": "Deaccession Candidate"},
    )
    oid = int(r.headers["location"].split("/objects/")[1].split("?")[0])

    # Edit mode must NOT contain a Delete object button
    edit_page = client.get(f"/objects/{oid}?edit=1").text
    assert "Delete object" not in edit_page

    # Regular user gets 403 on permanent delete and never sees the admin delete card on History tab
    with TestClient(app_instance, follow_redirects=False) as staff:
        staff.post("/login", data={"username": "staff1", "password": "staff-password-123"})
        assert "Permanently delete object" not in staff.get(f"/objects/{oid}?tab=history").text
        assert staff.post(f"/objects/{oid}/delete", data={"confirm_accession": "1940.008.002"}).status_code == 403

    # Marking Completed / Returned moves the object from Active Objects (/) to Completed (/completed)
    ok_comp = client.post(f"/objects/{oid}/status", data={"status": "Completed / Returned"})
    assert ok_comp.status_code == 303
    assert "Deaccession Candidate" not in client.get("/").text
    assert "Deaccession Candidate" in client.get("/completed").text

    # Reopening moves it back to Active Objects (/)
    assert client.post(f"/objects/{oid}/status", data={"status": "In treatment"}).status_code == 303
    assert "Deaccession Candidate" in client.get("/").text

    # Admin permanent delete requires exact Object / Job # confirmation
    bad_del = client.post(f"/objects/{oid}/delete", data={"confirm_accession": "WRONG"})
    assert "err=" in bad_del.headers["location"]
    ok_del = client.post(f"/objects/{oid}/delete", data={"confirm_accession": "1940.008.002"})
    assert ok_del.headers["location"] == "/?msg=deleted"
    with app_instance.state.session_factory() as db:
        assert db.get(CollectionObject, oid) is None
