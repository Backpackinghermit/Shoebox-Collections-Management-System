"""Tests for the Core Report Export Framework (HTML print view + streaming CSV)."""

from __future__ import annotations

from fastapi.testclient import TestClient


def _bootstrap(client: TestClient) -> None:
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Reports Museum",
            "admin_username": "admin",
            "admin_display_name": "Admin",
            "admin_password": "AdminPassword123!",
            "enable_exhibitions": "true",
            "backup_frequency": "daily",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303


def test_reports_index_html_print_and_streaming_csv(client: TestClient) -> None:
    _bootstrap(client)
    client.post(
        "/objects/new",
        data={"accession_number": "2026.50", "title": "Brass Sextant", "status": "On view"},
        follow_redirects=False,
    )
    client.post(
        "/objects/new",
        data={"accession_number": "2026.51", "title": "Wooden Chest", "status": "In storage"},
        follow_redirects=False,
    )

    idx = client.get("/reports")
    assert idx.status_code == 200
    assert "Object list" in idx.text
    assert "Objects missing photos" in idx.text

    # Printable HTML filtered by status
    html_rep = client.get("/reports/object_list/run?format=html&status=On+view")
    assert html_rep.status_code == 200
    assert "Brass Sextant" in html_rep.text
    assert "Wooden Chest" not in html_rep.text

    # Streaming CSV
    csv_rep = client.get("/reports/object_list/run?format=csv")
    assert csv_rep.status_code == 200
    assert "text/csv" in csv_rep.headers["content-type"]
    assert "Object / Job #,Title,Client" in csv_rep.text
    assert "2026.50,Brass Sextant," in csv_rep.text
    assert "2026.51,Wooden Chest," in csv_rep.text

    # Missing photos report
    mp_rep = client.get("/reports/missing_photos/run?format=csv")
    assert mp_rep.status_code == 200
    assert "2026.50,Brass Sextant" in mp_rep.text
