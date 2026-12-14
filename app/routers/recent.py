"""Recent tab router: recently viewed and recently edited objects for the current user."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import CollectionObject, ObjectImage, RecentObjectView, User
from app.modules import get_enabled_modules
from app.security import get_db, require_user
from app.services.setup_service import get_setting, is_setup_completed

router = APIRouter()


def _fetch_recent_bucket(db: Session, *, user_id: int, action: str, limit: int = 25) -> list[dict[str, object]]:
    stmt = (
        select(RecentObjectView, CollectionObject)
        .join(CollectionObject, CollectionObject.id == RecentObjectView.object_id)
        .options(selectinload(CollectionObject.current_location))
        .where(
            RecentObjectView.user_id == user_id,
            RecentObjectView.action == action,
        )
        .order_by(RecentObjectView.occurred_at.desc(), RecentObjectView.id.desc())
        .limit(limit)
    )
    rows = db.execute(stmt).all()
    obj_ids = [obj.id for _, obj in rows]
    thumbs: dict[int, str] = {}
    if obj_ids:
        img_rows = db.execute(
            select(ObjectImage)
            .where(ObjectImage.object_id.in_(obj_ids))
            .order_by(ObjectImage.is_primary.desc(), ObjectImage.sort_order.asc(), ObjectImage.id.asc())
        ).scalars().all()
        for im in img_rows:
            if im.object_id not in thumbs:
                thumbs[im.object_id] = im.thumb_path

    return [
        {
            "obj": obj,
            "occurred_at": rv.occurred_at,
            "thumb_path": thumbs.get(obj.id),
        }
        for rv, obj in rows
    ]


@router.get("/recent", response_class=HTMLResponse)
def recent_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    recently_edited = _fetch_recent_bucket(db, user_id=current_user.id, action="edited", limit=25)
    recently_viewed = _fetch_recent_bucket(db, user_id=current_user.id, action="viewed", limit=25)

    return request.app.state.templates.TemplateResponse(
        request,
        "recent/index.html",
        {
            "current_user": current_user,
            "institution_name": get_setting(db, "institution_name", "Collections"),
            "enabled_modules": get_enabled_modules(db),
            "active_tab": "recent",
            "recently_edited": recently_edited,
            "recently_viewed": recently_viewed,
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
        },
    )
