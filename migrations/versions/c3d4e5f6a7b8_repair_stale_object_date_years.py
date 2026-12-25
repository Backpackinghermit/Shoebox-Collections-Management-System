"""repair_stale_object_date_years

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-12-24 19:10:00.000000
"""

from __future__ import annotations

import json
import re
from collections import defaultdict

from alembic import op
import sqlalchemy as sa


revision = "c3d4e5f6a7b8"
down_revision = "b2c3d4e5f6a7"
branch_labels = None
depends_on = None

_YEAR_RE = re.compile(r"\b(1[0-9]{3}|20[0-9]{2})\b")


def _extract_years(date_display: str | None) -> tuple[int | None, int | None]:
    if not date_display:
        return None, None
    years = [int(m) for m in _YEAR_RE.findall(date_display)]
    if len(years) == 1:
        return years[0], years[0]
    if len(years) >= 2:
        return min(years[0], years[-1]), max(years[0], years[-1])
    return None, None


def repair_stale_object_date_years(bind: sa.Connection) -> int:
    """Repair objects whose date_start/date_end no longer match date_display.

    Rows with non-numeric date_display (e.g. 'Victorian era') keep deliberately set
    years unless audit_logs shows those exact years were left over from an earlier
    numeric date_display value.
    """
    prior_date_years: dict[int, set[tuple[int | None, int | None]]] = defaultdict(set)
    audit_rows = bind.execute(
        sa.text(
            "SELECT entity_id, changes_json FROM audit_logs "
            "WHERE entity_type = 'object' AND changes_json IS NOT NULL"
        )
    ).fetchall()
    for entity_id, changes_json in audit_rows:
        try:
            oid = int(entity_id)
            changes = json.loads(changes_json)
        except (TypeError, ValueError):
            continue
        if isinstance(changes, dict) and "date_display" in changes:
            old_dd = (changes.get("date_display") or {}).get("old")
            oy = _extract_years(str(old_dd) if old_dd is not None else None)
            if oy[0] is not None:
                prior_date_years[oid].add(oy)

    rows = bind.execute(
        sa.text("SELECT id, date_display, date_start, date_end FROM objects")
    ).fetchall()

    updated = 0
    for oid, date_display, date_start, date_end in rows:
        calc_start, calc_end = _extract_years(date_display)
        if calc_start is not None:
            if (date_start, date_end) != (calc_start, calc_end):
                bind.execute(
                    sa.text(
                        "UPDATE objects SET date_start = :ds, date_end = :de WHERE id = :oid"
                    ),
                    {"ds": calc_start, "de": calc_end, "oid": oid},
                )
                updated += 1
        elif date_start is not None or date_end is not None:
            if (date_start, date_end) in prior_date_years.get(int(oid), set()):
                bind.execute(
                    sa.text(
                        "UPDATE objects SET date_start = NULL, date_end = NULL WHERE id = :oid"
                    ),
                    {"oid": oid},
                )
                updated += 1
    return updated


def upgrade() -> None:
    repair_stale_object_date_years(op.get_bind())


def downgrade() -> None:
    pass
