"""Regression tests for Round 4 review follow-up fixes."""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import AuditLog, CollectionObject, Vocabulary, VocabularyTerm
from app.services.object_service import parse_date_years

REPO_ROOT = Path(__file__).resolve().parent.parent


def _bootstrap(client: TestClient) -> None:
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Round 4 Test Museum",
            "admin_username": "admin",
            "admin_display_name": "Admin User",
            "admin_password": "admin-password-123",
            "enable_exhibitions": "true",
            "enable_loans": "true",
            "enable_accessions": "true",
            "enable_condition_reports": "true",
            "enable_vocabularies": "true",
            "backup_frequency": "daily",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303


def test_no_inline_js_confirm_interpolation_and_apostrophe_xss_safety(
    client: TestClient, app_instance
) -> None:
    # 1. Static check across all HTML templates: no inline JS handler may interpolate Jinja into confirm(...)
    templates_dir = REPO_ROOT / "app" / "templates"
    unsafe_confirm_re = re.compile(r'on[a-z]+\s*=\s*"[^"]*confirm\([^"]*\{\{', re.IGNORECASE | re.DOTALL)
    offenders: list[str] = []
    for html_file in sorted(templates_dir.rglob("*.html")):
        content = html_file.read_text(encoding="utf-8")
        if unsafe_confirm_re.search(content):
            offenders.append(str(html_file.relative_to(REPO_ROOT)))
    assert offenders == [], f"Unsafe Jinja interpolation inside inline confirm(): {offenders}"

    # 2. Runtime rendering check with apostrophes, quotes, and JS breakout payload
    _bootstrap(client)
    payload = "Smith's \"Special\"'); alert(1); ('"

    # Object + object document
    r_obj = client.post(
        "/objects/new",
        data={"accession_number": "2026.900", "title": "Apostrophe Test Object"},
        follow_redirects=False,
    )
    assert r_obj.status_code == 303
    obj_id = int(r_obj.headers["location"].split("/objects/")[1].split("?")[0])

    r_odoc = client.post(
        f"/objects/{obj_id}/documents",
        data={"title": payload, "doc_type": "Other"},
        files={"file": ("note.txt", io.BytesIO(b"document body"), "text/plain")},
        follow_redirects=False,
    )
    assert r_odoc.status_code == 303
    obj_docs_html = client.get(f"/objects/{obj_id}?tab=documents").text
    assert "this.dataset.title" in obj_docs_html
    for m in re.finditer(r'onsubmit="([^"]*)"', obj_docs_html):
        assert "alert(1)" not in m.group(1)
        assert "Smith" not in m.group(1)

    # Custom list
    r_list = client.post(
        "/objects/views/new",
        data={
            "name": payload,
            "description": "Test list",
            "start_with": "selected",
            "selected_ids": str(obj_id),
        },
        follow_redirects=False,
    )
    assert r_list.status_code == 303
    list_id = int(r_list.headers["location"].split("list:")[1].split("&")[0])
    list_html = client.get(f"/?view=list:{list_id}").text
    assert "this.dataset.name" in list_html
    for m in re.finditer(r'onsubmit="([^"]*)"', list_html):
        assert "alert(1)" not in m.group(1)
        assert "Smith" not in m.group(1)

    # Client delete confirmation safety
    r_client = client.post(
        "/clients/new",
        data={
            "name": payload,
            "contact_person": "Alex Contact",
        },
        follow_redirects=False,
    )
    assert r_client.status_code == 303
    client_id = int(r_client.headers["location"].split("/clients/")[1].split("?")[0])
    client_html = client.get(f"/clients/{client_id}?edit=1").text
    assert "this.dataset.name" in client_html
    for m in re.finditer(r'onsubmit="([^"]*)"', client_html):
        assert "alert(1)" not in m.group(1)
        assert "Smith" not in m.group(1)


def test_seed_demo_cli_requires_data_dir_and_refuses_non_empty_database(
    tmp_path: Path, client: TestClient, app_instance
) -> None:
    script = REPO_ROOT / "scripts" / "seed_demo.py"
    env = os.environ.copy()
    site_pkgs = str(REPO_ROOT / ".venv" / "lib" / "python3.12" / "site-packages")
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{site_pkgs}:{existing_pp}" if existing_pp else site_pkgs

    # 1. Missing --data-dir must fail immediately
    no_flag = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert no_flag.returncode != 0
    assert "--data-dir" in no_flag.stderr

    # 2. Initialized collection database (setup completed, 0 objects) must be refused without --force
    _bootstrap(client)
    live_dir = app_instance.state.config.data_dir
    refuse_live = subprocess.run(
        [sys.executable, str(script), "--data-dir", str(live_dir), "--count", "3"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert refuse_live.returncode == 1
    assert "Refusing to seed demo data into non-empty database" in refuse_live.stderr

    # 3. Fresh empty directory succeeds
    fresh_dir = tmp_path / "fresh_demo"
    ok_fresh = subprocess.run(
        [sys.executable, str(script), "--data-dir", str(fresh_dir), "--count", "3"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_fresh.returncode == 0, ok_fresh.stderr
    assert "Seeded 3 demo objects" in ok_fresh.stdout

    # 4. Re-running against that now non-empty directory without --force is refused
    refuse_again = subprocess.run(
        [sys.executable, str(script), "--data-dir", str(fresh_dir), "--count", "5"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert refuse_again.returncode == 1
    assert "Refusing to seed demo data into non-empty database" in refuse_again.stderr

    # 5. Passing --force explicitly allows topping up
    forced = subprocess.run(
        [sys.executable, str(script), "--data-dir", str(fresh_dir), "--count", "5", "--force"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert forced.returncode == 0, forced.stderr
    assert "Seeded " in forced.stdout


def test_vocabulary_merge_sample_preview_per_object_audit_and_undo(
    client: TestClient, app_instance
) -> None:
    _bootstrap(client)

    # Seed default vocabularies
    assert client.get("/vocabularies").status_code == 200
    with app_instance.state.session_factory() as db:
        vocab = db.execute(
            select(Vocabulary).where(Vocabulary.vocab_key == "object_type")
        ).scalar_one()
        vocab_id = vocab.id

    assert client.post(
        f"/vocabularies/{vocab_id}/terms",
        data={"term": "Quilt"},
        follow_redirects=False,
    ).status_code == 303

    with app_instance.state.session_factory() as db:
        quilt_term = db.execute(
            select(VocabularyTerm).where(
                VocabularyTerm.vocabulary_id == vocab_id,
                VocabularyTerm.term == "Quilt",
            )
        ).scalar_one()
        quilt_id = quilt_term.id

    # Create two objects with drifted value "bedquilt" and one with "blanket"
    r1 = client.post(
        "/objects/new",
        data={"accession_number": "2026.10", "title": "Log Cabin Quilt", "object_type": "bedquilt"},
        follow_redirects=False,
    )
    r2 = client.post(
        "/objects/new",
        data={"accession_number": "2026.11", "title": "Star Quilt", "object_type": "bedquilt"},
        follow_redirects=False,
    )
    r3 = client.post(
        "/objects/new",
        data={"accession_number": "2026.12", "title": "Wool Blanket", "object_type": "blanket"},
        follow_redirects=False,
    )
    assert r1.status_code == r2.status_code == r3.status_code == 303
    obj1_id = int(r1.headers["location"].split("/objects/")[1].split("?")[0])
    obj2_id = int(r2.headers["location"].split("/objects/")[1].split("?")[0])

    # Vocabulary page includes affected object samples for preview before merging
    vpage = client.get(f"/vocabularies?id={vocab_id}").text
    assert "2026.10 — Log Cabin Quilt" in vpage
    assert "2026.11 — Star Quilt" in vpage

    # Merge "bedquilt" -> "Quilt" with synonym enabled
    r_merge = client.post(
        f"/vocabularies/{vocab_id}/merge",
        data={
            "source_value": "bedquilt",
            "target_term_id": str(quilt_id),
            "save_as_synonym": "true",
        },
        follow_redirects=False,
    )
    assert r_merge.status_code == 303
    assert "msg=merged" in r_merge.headers["location"]

    with app_instance.state.session_factory() as db:
        o1 = db.get(CollectionObject, obj1_id)
        o2 = db.get(CollectionObject, obj2_id)
        assert o1 is not None and o1.object_type == "Quilt"
        assert o2 is not None and o2.object_type == "Quilt"
        o2_version = o2.version

        term_row = db.get(VocabularyTerm, quilt_id)
        assert term_row is not None and "bedquilt" in (term_row.synonyms or "")

        obj_logs = list(
            db.execute(
                select(AuditLog).where(AuditLog.action == "vocab_merge_object")
            ).scalars().all()
        )
        assert len(obj_logs) == 2
        batch_id = obj_logs[0].batch_id
        assert batch_id is not None

    # Recent merges section shows Undo merge button
    after_merge_html = client.get(f"/vocabularies?id={vocab_id}").text
    assert "Recent merges" in after_merge_html
    assert f"/vocabularies/{vocab_id}/merge/{batch_id}/undo" in after_merge_html

    # Modify obj2 afterwards so undo should safely skip it rather than clobbering later edits
    r_edit2 = client.post(
        f"/objects/{obj2_id}/edit",
        data={
            "version": str(o2_version),
            "accession_number": "2026.11",
            "title": "Star Quilt",
            "object_type": "Coverlet",
            "status": "In storage",
        },
        follow_redirects=False,
    )
    assert r_edit2.status_code == 303

    # Undo the vocabulary merge
    r_undo = client.post(
        f"/vocabularies/{vocab_id}/merge/{batch_id}/undo",
        follow_redirects=False,
    )
    assert r_undo.status_code == 303
    assert "msg=merge_undone" in r_undo.headers["location"]

    with app_instance.state.session_factory() as db:
        o1_after = db.get(CollectionObject, obj1_id)
        o2_after = db.get(CollectionObject, obj2_id)
        assert o1_after is not None and o1_after.object_type == "bedquilt"
        assert o2_after is not None and o2_after.object_type == "Coverlet"

        term_after = db.get(VocabularyTerm, quilt_id)
        assert term_after is not None and "bedquilt" not in (term_after.synonyms or "")

    # Second undo attempt is rejected cleanly
    r_undo_twice = client.post(
        f"/vocabularies/{vocab_id}/merge/{batch_id}/undo",
        follow_redirects=False,
    )
    assert r_undo_twice.status_code == 303
    assert "err=" in r_undo_twice.headers["location"]

    # Unchecked save_as_synonym (omitted field) does NOT add a synonym
    r_merge_nosyn = client.post(
        f"/vocabularies/{vocab_id}/merge",
        data={
            "source_value": "blanket",
            "target_term_id": str(quilt_id),
        },
        follow_redirects=False,
    )
    assert r_merge_nosyn.status_code == 303
    with app_instance.state.session_factory() as db:
        term_final = db.get(VocabularyTerm, quilt_id)
        assert term_final is not None and "blanket" not in (term_final.synonyms or "")


def test_installer_and_docs_cover_domain_firewall_and_stop_running_service() -> None:
    iss = (REPO_ROOT / "installer.iss").read_text(encoding="utf-8")
    assert "profile=private,domain" in iss
    assert "CloseApplications=yes" in iss
    assert "function PrepareToInstall" in iss
    assert '/End /TN "ShoeboxServer"' in iss
    assert '/F /IM "{#MyAppExeName}"' in iss
    assert 'Name: "autostart_service";' in iss
    autostart_line = next(ln for ln in iss.splitlines() if 'Name: "autostart_service";' in ln)
    assert "Flags: unchecked" in autostart_line
    assert "Flags: checkedonce" not in autostart_line

    install_guide = (REPO_ROOT / "docs" / "INSTALL_GUIDE.md").read_text(encoding="utf-8")
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "Private" in install_guide and "Domain" in install_guide and "Public" in install_guide
    assert "Private" in readme and "Domain" in readme and "Public" in readme


def test_windows_tray_autostart_registry_helpers() -> None:
    import run as launcher

    store: dict[tuple[str, str], str] = {}

    class _FakeKey:
        def __init__(self, path: str) -> None:
            self.path = path

        def __enter__(self) -> "_FakeKey":
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    class _FakeWinreg:
        HKEY_CURRENT_USER = "HKCU"
        KEY_READ = 1
        KEY_SET_VALUE = 2
        REG_SZ = 1

        def OpenKey(self, _hive: str, path: str, _res: int, _acc: int) -> _FakeKey:
            return _FakeKey(path)

        def QueryValueEx(self, key: _FakeKey, name: str) -> tuple[str, int]:
            k = (key.path, name)
            if k not in store:
                raise FileNotFoundError(name)
            return store[k], self.REG_SZ

        def SetValueEx(self, key: _FakeKey, name: str, _res: int, _typ: int, val: str) -> None:
            store[(key.path, name)] = val

        def DeleteValue(self, key: _FakeKey, name: str) -> None:
            k = (key.path, name)
            if k not in store:
                raise FileNotFoundError(name)
            del store[k]

    fake = _FakeWinreg()
    assert launcher._get_windows_autostart_enabled(winreg_mod=fake) is False
    assert launcher._set_windows_autostart(True, exe_path=r"C:\Program Files\Shoebox\Shoebox.exe", winreg_mod=fake) is True
    assert launcher._get_windows_autostart_enabled(winreg_mod=fake) is True
    assert store[(launcher._WINDOWS_RUN_KEY, launcher._WINDOWS_RUN_VALUE)] == r'"C:\Program Files\Shoebox\Shoebox.exe" --no-browser'
    assert launcher._set_windows_autostart(False, winreg_mod=fake) is False
    assert launcher._get_windows_autostart_enabled(winreg_mod=fake) is False
    # Idempotent disable when already absent
    assert launcher._set_windows_autostart(False, winreg_mod=fake) is False


def test_expanded_date_parsing_and_bce_ce_chronological_sort(client: TestClient) -> None:
    # Unit checks across common catalog notations
    assert parse_date_years("1850s") == (1850, 1859)
    assert parse_date_years("1850s-1870s") == (1850, 1879)
    assert parse_date_years("c1850") == (1850, 1850)
    assert parse_date_years("ca.1850") == (1850, 1850)
    assert parse_date_years("c. 1850") == (1850, 1850)
    assert parse_date_years("1939-45") == (1939, 1945)
    assert parse_date_years("1914–18") == (1914, 1918)
    assert parse_date_years("1989-11-03") == (1989, 1989)
    assert parse_date_years("1989-11") == (1989, 1989)
    assert parse_date_years("1200 BCE") == (-1200, -1200)
    assert parse_date_years("c. 500 BC") == (-500, -500)
    assert parse_date_years("500 B.C.") == (-500, -500)
    assert parse_date_years("1200-1150 BCE") == (-1200, -1150)
    assert parse_date_years("500s BCE") == (-509, -500)
    assert parse_date_years("50 BCE - 20 CE") == (-50, 20)
    assert parse_date_years("100 B.C. to A.D. 50") == (-100, 50)
    assert parse_date_years("79 CE") == (79, 79)
    assert parse_date_years("AD 79") == (79, 79)
    assert parse_date_years("A.D. 325") == (325, 325)

    # End-to-end sort check on All Objects
    _bootstrap(client)
    records = [
        ("2026.501", "WWII Poster", "1939-45"),
        ("2026.502", "Bronze Age Amphora", "1200 BCE"),
        ("2026.503", "Pompeii Lamp", "79 CE"),
        ("2026.504", "Daguerreotype Portrait", "c1850"),
        ("2026.505", "Attic Kylix", "c. 500 BC"),
    ]
    for acc, title, date_str in records:
        r = client.post(
            "/objects/new",
            data={"accession_number": acc, "title": title, "date_display": date_str},
            follow_redirects=False,
        )
        assert r.status_code == 303

    sorted_html = client.get("/?sort=date&dir=asc").text
    expected_order = [
        "Bronze Age Amphora",
        "Attic Kylix",
        "Pompeii Lamp",
        "Daguerreotype Portrait",
        "WWII Poster",
    ]
    positions = [sorted_html.index(title) for title in expected_order]
    assert positions == sorted(positions), f"Chronological sort order mismatch: {positions}"
