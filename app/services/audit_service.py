"""Audit logging helpers for tracking record changes."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog, User


def log_audit_event(
    db: Session,
    *,
    user: User | None,
    entity_type: str,
    entity_id: str | int | None,
    action: str,
    summary: str,
    changes: dict[str, dict[str, Any]] | None = None,
    batch_id: str | None = None,
) -> AuditLog:
    """Append an AuditLog entry to the current database session (caller commits)."""
    entry = AuditLog(
        batch_id=batch_id,
        user_id=user.id if user else None,
        username_snapshot=user.display_name if user else "System",
        entity_type=entity_type,
        entity_id=str(entity_id) if entity_id is not None else None,
        action=action,
        summary=summary[:500],
        changes_json=json.dumps(changes, default=str) if changes else None,
    )
    db.add(entry)
    return entry


def list_entity_audit_logs(
    db: Session,
    *,
    entity_type: str,
    entity_id: str | int,
    limit: int = 100,
    since: Any = None,
) -> list[dict[str, Any]]:
    """Return recent audit logs for a specific entity with decoded field diffs.

    ``since`` (a datetime) drops entries older than the entity itself; SQLite can reuse the id
    of a deleted row, so this keeps a new record's history free of a previous record's entries.
    """
    stmt = (
        select(AuditLog)
        .where(
            AuditLog.entity_type == entity_type,
            AuditLog.entity_id == str(entity_id),
        )
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(limit)
    )
    if since is not None:
        stmt = stmt.where(AuditLog.created_at >= since)
    rows = db.execute(stmt).scalars().all()
    results: list[dict[str, Any]] = []
    for row in rows:
        parsed_changes: dict[str, Any] = {}
        if row.changes_json:
            try:
                parsed_changes = json.loads(row.changes_json)
            except ValueError:
                parsed_changes = {}
        results.append(
            {
                "id": row.id,
                "username": row.username_snapshot,
                "action": row.action,
                "summary": row.summary,
                "changes": parsed_changes,
                "created_at": row.created_at,
            }
        )
    return results
