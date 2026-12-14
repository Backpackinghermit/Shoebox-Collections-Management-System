"""20,000-object performance benchmark for search, sort, filter, EAV custom fields, and HTML rendering."""

from __future__ import annotations

import argparse
from datetime import date
from decimal import Decimal
from pathlib import Path
import statistics
import sys
import tempfile
import time
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient
from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from app.main import create_app
from app.models import (
    CollectionObject,
    CustomFieldDefinition,
    CustomFieldValue,
    Exhibition,
    ExhibitionObject,
    Loan,
    LoanObject,
    Location,
    utcnow,
)
from app.services.setup_service import complete_initial_setup

CATEGORIES = ("Textile", "Ceramic", "Photograph", "Tool", "Document", "Furniture", "Metalwork", "Basketry")
MAKERS = (
    "Unknown Regional Maker",
    "Eleanor Vance",
    "Harbor Ironworks",
    "M. K. Takahashi",
    "Riverbend Pottery",
    "Shaker Community Workshop",
    "Abenaki Weaver",
    "Samuel & Sons Printing",
)
MATERIALS = (
    "Cotton, natural indigo dye",
    "Salt-glazed stoneware",
    "Silver gelatin print on baryta paper",
    "Forged wrought iron, white oak handle",
    "Rag paper, iron gall ink",
    "Eastern white pine, milk paint",
    "Hammered brass, copper rivets",
    "Black ash splint, sweetgrass",
)
STATUSES = ("In storage", "In storage", "In storage", "On view", "Needs conservation", "On loan")
REGIONS = ("New England", "Mid-Atlantic", "Great Lakes", "Pacific Northwest", "Appalachia")


def seed_large_dataset(
    db: Session,
    *,
    object_count: int = 20_000,
    admin_user_id: int = 1,
) -> dict[str, int]:
    """Bulk-insert `object_count` realistic objects, locations, EAV custom values, and module links."""
    now = utcnow()

    # 1. Create 12 managed locations
    loc_ids: list[int] = []
    for wing_i, wing in enumerate(("Main Building", "Storage Annex", "North Gallery"), start=1):
        parent = Location(name=wing, full_path=wing, is_active=True, created_at=now)
        db.add(parent)
        db.flush()
        for shelf_i in range(1, 5):
            room_name = f"Room {wing_i}.{shelf_i}"
            child = Location(
                name=room_name,
                full_path=f"{wing} > {room_name}",
                parent_id=parent.id,
                is_active=True,
                created_at=now,
            )
            db.add(child)
            db.flush()
            loc_ids.append(child.id)

    # 2. Create 2 custom fields (1 choice shown in table, 1 numeric)
    cf_region = CustomFieldDefinition(
        field_key="origin_region",
        label="Origin Region",
        field_type="choice",
        choices_json='["New England", "Mid-Atlantic", "Great Lakes", "Pacific Northwest", "Appalachia"]',
        show_in_table=True,
        sort_order=0,
        created_at=now,
    )
    cf_weight = CustomFieldDefinition(
        field_key="weight_grams",
        label="Weight (g)",
        field_type="number",
        show_in_table=False,
        sort_order=1,
        created_at=now,
    )
    db.add_all([cf_region, cf_weight])
    db.flush()

    # 3. Bulk-insert objects in batches of 2,500
    batch_size = 2500
    for start in range(0, object_count, batch_size):
        end = min(object_count, start + batch_size)
        obj_rows: list[dict[str, Any]] = []
        for i in range(start, end):
            year = 1780 + (i % 240)
            cat = CATEGORIES[i % len(CATEGORIES)]
            maker = MAKERS[i % len(MAKERS)]
            mat = MATERIALS[i % len(MATERIALS)]
            obj_rows.append(
                {
                    "accession_number": f"{year}.{(i // 100) + 1:04d}.{(i % 100) + 1:03d}",
                    "title": f"{cat} Study Piece #{i + 1}",
                    "object_type": cat,
                    "description": f"Cataloged {cat.lower()} specimen #{i + 1} from regional collection holdings.",
                    "maker": maker,
                    "date_display": f"ca. {year}",
                    "date_start": year,
                    "date_end": year,
                    "medium": mat,
                    "dimensions": f"{15 + (i % 60)} x {10 + (i % 45)} cm",
                    "condition": "Good" if i % 7 else "Fair",
                    "provenance": "Transferred from County Historical Archive.",
                    "credit_line": "Gift of the Founders Fund",
                    "keywords": f"{cat.lower()}, regional, archive",
                    "status": STATUSES[i % len(STATUSES)],
                    "current_location_id": loc_ids[i % len(loc_ids)],
                    "version": 1,
                    "created_at": now,
                    "created_by": admin_user_id,
                    "updated_at": now,
                    "updated_by": admin_user_id,
                }
            )
        db.execute(insert(CollectionObject), obj_rows)
        db.flush()

    # 4. Bulk-insert 2 typed EAV custom field values per object (40,000 EAV rows for 20k objects)
    all_oids = list(
        db.execute(select(CollectionObject.id).order_by(CollectionObject.id.asc())).scalars().all()
    )
    for start in range(0, len(all_oids), batch_size):
        chunk_ids = all_oids[start : start + batch_size]
        cf_rows: list[dict[str, Any]] = []
        for idx_offset, oid in enumerate(chunk_ids):
            seq = start + idx_offset
            cf_rows.append(
                {
                    "object_id": oid,
                    "field_id": cf_region.id,
                    "value_text": REGIONS[seq % len(REGIONS)],
                    "value_number": None,
                    "value_date": None,
                }
            )
            cf_rows.append(
                {
                    "object_id": oid,
                    "field_id": cf_weight.id,
                    "value_text": None,
                    "value_number": Decimal(100 + (seq % 4900)),
                    "value_date": None,
                }
            )
        db.execute(insert(CustomFieldValue), cf_rows)
        db.flush()

    # 5. Add sample exhibition and loan memberships
    exh = Exhibition(
        name="Bicentennial Crafts Survey",
        venue="North Gallery",
        opens_on=date(2026, 9, 1),
        closes_on=date(2027, 3, 1),
        status="current",
        created_by=admin_user_id,
    )
    loan = Loan(
        loan_number="L-2026-900",
        direction="outgoing",
        counterparty_name="State Folk Art Museum",
        start_date=date(2026, 6, 1),
        end_date=date(2027, 6, 1),
        status="active",
        created_by=admin_user_id,
    )
    db.add_all([exh, loan])
    db.flush()

    db.execute(
        insert(ExhibitionObject),
        [
            {"exhibition_id": exh.id, "object_id": oid, "sort_order": idx, "prep_status": "done"}
            for idx, oid in enumerate(all_oids[:60])
        ],
    )
    db.execute(
        insert(LoanObject),
        [{"loan_id": loan.id, "object_id": oid} for oid in all_oids[60:85]],
    )
    db.commit()

    return {
        "objects": len(all_oids),
        "custom_values": len(all_oids) * 2,
        "region_field_id": cf_region.id,
        "weight_field_id": cf_weight.id,
        "sample_location_id": loc_ids[0],
        "midpoint_object_id": all_oids[len(all_oids) // 2],
    }


def _time_call(fn: Callable[[], Any], repeats: int = 3) -> tuple[float, float, Any]:
    """Run `fn` `repeats` times and return (median_ms, max_ms, last_result)."""
    samples_ms: list[float] = []
    last: Any = None
    for _ in range(repeats):
        t0 = time.perf_counter()
        last = fn()
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(samples_ms), max(samples_ms), last


def run_benchmark(object_count: int = 20_000, data_dir: Path | None = None) -> list[dict[str, Any]]:
    """Seed `object_count` objects and benchmark HTTP search/sort/filter/detail renders."""
    own_tmp: tempfile.TemporaryDirectory[str] | None = None
    if data_dir is None:
        own_tmp = tempfile.TemporaryDirectory(prefix="collections_bench20k_")
        target_dir = Path(own_tmp.name)
    else:
        target_dir = data_dir

    try:
        app = create_app(data_dir=target_dir, auto_migrate=True, enable_scheduler=False)
        t_seed0 = time.perf_counter()
        with app.state.session_factory() as db:
            admin = complete_initial_setup(
                db,
                app.state.config,
                institution_name="Benchmark Historical Society",
                admin_username="admin",
                admin_display_name="Ada Registrar",
                admin_password="admin-password-123",
                enable_exhibitions=True,
                enable_loans=True,
                backup_frequency="manual",
            )
            meta = seed_large_dataset(db, object_count=object_count, admin_user_id=admin.id)
        seed_secs = time.perf_counter() - t_seed0

        results: list[dict[str, Any]] = [
            {
                "scenario": f"Seed {meta['objects']:,} objects + {meta['custom_values']:,} EAV rows",
                "median_ms": round(seed_secs * 1000.0, 1),
                "max_ms": round(seed_secs * 1000.0, 1),
                "status": "OK",
            }
        ]

        with TestClient(app, follow_redirects=False) as client:
            login_resp = client.post(
                "/login", data={"username": "admin", "password": "admin-password-123"}
            )
            assert login_resp.status_code == 303

            reg_fid = meta["region_field_id"]
            loc_id = meta["sample_location_id"]
            mid_oid = meta["midpoint_object_id"]

            scenarios: list[tuple[str, str, float]] = [
                ("All Objects landing (page 1 of 20k + custom col)", "/", 500.0),
                ("HTMX live search across all fields (q=indigo)", "/?q=indigo", 600.0),
                ("Scoped search in Title (q=Basketry&scope=title)", "/?q=Basketry&scope=title", 450.0),
                ("Scoped search in Custom EAV (q=Appalachia&scope=custom)", "/?q=Appalachia&scope=custom", 450.0),
                ("Sort by Date descending", "/?sort=date&dir=desc", 500.0),
                ("Sort by EAV Custom Field", f"/?sort=cf:{reg_fid}&dir=asc", 600.0),
                (
                    "Combined header filter (Status + Year range + Location + EAV)",
                    f"/?f_status=In+storage&f_date_min=1850&f_date_max=1920&f_location_id={loc_id}&f_cf_{reg_fid}=New+England",
                    500.0,
                ),
                ("Object Detail Page + Prev/Next navigation", f"/objects/{mid_oid}", 300.0),
            ]

            for label, url, budget_ms in scenarios:
                headers = {"HX-Request": "true", "HX-Target": "objects-table-region"} if "HTMX" in label else {}
                med_ms, max_ms, resp = _time_call(lambda u=url, h=headers: client.get(u, headers=h), repeats=3)
                assert resp.status_code == 200, f"{label} returned HTTP {resp.status_code}"
                results.append(
                    {
                        "scenario": label,
                        "median_ms": round(med_ms, 1),
                        "max_ms": round(max_ms, 1),
                        "budget_ms": budget_ms,
                        "status": "PASS" if med_ms <= budget_ms else "SLOW",
                    }
                )
        return results
    finally:
        if own_tmp is not None:
            own_tmp.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 20,000-object performance benchmark.")
    parser.add_argument("--count", type=int, default=20_000, help="Number of objects to seed (default: 20000)")
    args = parser.parse_args()

    rows = run_benchmark(object_count=args.count)
    print(f"\nCollections Database — {args.count:,}-Object Performance Benchmark")
    print("-" * 86)
    print(f"{'Scenario':56s} | {'Median':>9s} | {'Max':>9s} | {'Status':>6s}")
    print("-" * 86)
    slow = 0
    for r in rows:
        if r["status"] == "SLOW":
            slow += 1
        print(f"{r['scenario']:56s} | {r['median_ms']:7.1f}ms | {r['max_ms']:7.1f}ms | {r['status']:>6s}")
    print("-" * 86)
    if slow:
        sys.exit(1)


if __name__ == "__main__":
    main()
