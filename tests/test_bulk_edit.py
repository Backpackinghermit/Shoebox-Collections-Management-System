"""Tests for Core Bulk Edit (preview, apply, optimistic locking, location move, and undo)."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import AuditLog, CollectionObject, Location, LocationHistory


def _bootstrap_admin(client: TestClient) -> None:
    resp = client.post(
        "/setup",
        data={
            "institution_name": "Bulk Edit Museum",
            "admin_username": "admin",
            "admin_display_name": "Admin",
            "admin_password": "AdminPassword123!",
            "enable_exhibitions": "true",
            "backup_frequency": "daily",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303


def _create_obj(client: TestClient, acc: str, title: str, maker: str = "Unknown") -> int:
    resp = client.post(
        "/objects/new",
        data={"accession_number": acc, "title": title, "maker": maker, "status": "In storage"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    return int(resp.headers["location"].split("/objects/")[1].split("?")[0])


def test_bulk_edit_preview_apply_conflict_and_undo(client: TestClient, app_instance) -> None:
    _bootstrap_admin(client)
    id1 = _create_obj(client, "2026.1", "Teapot", maker="J. Smith")
    id2 = _create_obj(client, "2026.2", "Teacup", maker="J. Smith")
    ids_csv = f"{id1},{id2}"

    # Preview find & replace
    prev = client.post(
        "/objects/bulk-edit/preview",
        data={
            "selected_ids": ids_csv,
            "action": "find_replace",
            "field": "maker",
            "find_text": "J. Smith",
            "replace_text": "Jane Smith",
        },
    )
    assert prev.status_code == 200
    assert "Jane Smith" in prev.text
    assert "2" in prev.text

    # Simulate a concurrent edit on id2 before apply (bump version from 1 -> 2)
    with app_instance.state.session_factory() as db:
        o2 = db.get(CollectionObject, id2)
        assert o2 is not None
        o2.version += 1
        db.commit()

    # Apply with stale version_map {id1: 1, id2: 1} -> id1 updates, id2 is skipped
    apply_resp = client.post(
        "/objects/bulk-edit/apply",
        data={
            "selected_ids": ids_csv,
            "version_map_json": json.dumps({str(id1): 1, str(id2): 1}),
            "action": "find_replace",
            "field": "maker",
            "find_text": "J. Smith",
            "replace_text": "Jane Smith",
        },
    )
    assert apply_resp.status_code == 200
    assert "1 skipped" in apply_resp.text

    with app_instance.state.session_factory() as db:
        o1 = db.get(CollectionObject, id1)
        o2 = db.get(CollectionObject, id2)
        assert o1 is not None and o1.maker == "Jane Smith"
        assert o2 is not None and o2.maker == "J. Smith"
        log = db.execute(select(AuditLog).where(AuditLog.action == "bulk_update")).scalar_one()
        batch_id = log.batch_id
        assert batch_id is not None

    # Undo the batch -> id1 reverts back to "J. Smith"
    undo_resp = client.post(f"/objects/bulk-edit/undo/{batch_id}", follow_redirects=False)
    assert undo_resp.status_code == 303
    with app_instance.state.session_factory() as db:
        o1 = db.get(CollectionObject, id1)
        assert o1 is not None and o1.maker == "J. Smith"


def test_bulk_edit_move_location_creates_history(client: TestClient, app_instance) -> None:
    _bootstrap_admin(client)
    id1 = _create_obj(client, "2026.10", "Lantern")
    id2 = _create_obj(client, "2026.11", "Compass")

    with app_instance.state.session_factory() as db:
        loc = Location(name="Vault A", full_path="Vault A", is_active=True)
        db.add(loc)
        db.commit()
        loc_id = loc.id

    apply_resp = client.post(
        "/objects/bulk-edit/apply",
        data={
            "selected_ids": f"{id1},{id2}",
            "version_map_json": json.dumps({str(id1): 1, str(id2): 1}),
            "action": "set_location",
            "location_id": str(loc_id),
            "move_reason": "Storm prep",
        },
    )
    assert apply_resp.status_code == 200

    with app_instance.state.session_factory() as db:
        hist = list(db.execute(select(LocationHistory)).scalars().all())
        assert len(hist) == 2
        assert all(h.to_location_id == loc_id and h.reason == "Storm prep" for h in hist)
