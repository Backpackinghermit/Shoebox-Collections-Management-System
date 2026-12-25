"""Authentication and user profile routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import User
from app.modules import get_enabled_modules
from app.security import (
    create_user_session,
    delete_user_session,
    get_db,
    get_optional_user,
    hash_password,
    require_user,
    revoke_all_user_sessions,
    verify_password,
)
from app.services.setup_service import get_setting, is_setup_completed

router = APIRouter()


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)
    if current_user is not None:
        return RedirectResponse(url="/", status_code=303)
    return request.app.state.templates.TemplateResponse(
        request,
        "login.html",
        {
            "current_user": None,
            "institution_name": get_setting(db, "institution_name", "Collections"),
            "error": None,
        },
    )


@router.post("/login/demo")
def demo_one_click_login(
    request: Request,
    role: str = Form("admin"),
    db: Session = Depends(get_db),
):
    config = request.app.state.config
    if not config.demo_mode:
        raise HTTPException(status_code=404, detail="Demo login is not enabled.")

    role_map = {"admin": "admin", "editor": "volunteer", "viewer": "viewer"}
    target_username = role_map.get(role.strip().lower(), "admin")
    user = db.execute(
        select(User).where(func.lower(User.username) == target_username.lower())
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        raise HTTPException(status_code=404, detail="Demo account not found.")

    client_ip = request.client.host if request.client else "unknown"
    token = create_user_session(
        db,
        user,
        max_age_seconds=config.session_max_age_seconds,
        ip_address=client_ip,
        user_agent=request.headers.get("user-agent"),
    )
    response = RedirectResponse(url="/", status_code=303)
    response.set_cookie(
        key=config.session_cookie_name,
        value=token,
        max_age=config.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return response


@router.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    if not is_setup_completed(db):
        return RedirectResponse(url="/setup", status_code=303)

    limiter = request.app.state.login_limiter
    client_ip = request.client.host if request.client else "unknown"
    rate_key = f"{client_ip}:{username.strip().lower()}"

    if limiter.is_blocked(rate_key, ip=client_ip):
        return request.app.state.templates.TemplateResponse(
            request,
            "login.html",
            {
                "current_user": None,
                "institution_name": get_setting(db, "institution_name", "Collections"),
                "error": "Too many failed login attempts. Please wait a few minutes and try again.",
            },
            status_code=429,
        )

    user = db.execute(
        select(User).where(func.lower(User.username) == username.strip().lower())
    ).scalar_one_or_none()
    if user is None or not user.is_active or not verify_password(password, user.password_hash):
        limiter.record_failure(rate_key, ip=client_ip)
        return request.app.state.templates.TemplateResponse(
            request,
            "login.html",
            {
                "current_user": None,
                "institution_name": get_setting(db, "institution_name", "Collections"),
                "error": "Invalid username or password.",
            },
            status_code=401,
        )

    limiter.reset(rate_key)
    config = request.app.state.config
    token = create_user_session(
        db,
        user,
        max_age_seconds=config.session_max_age_seconds,
        ip_address=client_ip,
        user_agent=request.headers.get("user-agent"),
    )
    response = RedirectResponse(url="/", status_code=303)
    response.set_cookie(
        key=config.session_cookie_name,
        value=token,
        max_age=config.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return response


@router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    config = request.app.state.config
    raw_token = request.cookies.get(config.session_cookie_name)
    delete_user_session(db, raw_token)
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(config.session_cookie_name)
    return response


@router.get("/profile", response_class=HTMLResponse)
def profile_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    return request.app.state.templates.TemplateResponse(
        request,
        "profile.html",
        {
            "current_user": current_user,
            "institution_name": get_setting(db, "institution_name", "Collections"),
            "enabled_modules": get_enabled_modules(db),
            "active_tab": "",
            "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
            "message": None,
            "error": None,
        },
    )


@router.post("/profile/password", response_class=HTMLResponse)
def change_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
):
    ctx = {
        "current_user": current_user,
        "institution_name": get_setting(db, "institution_name", "Collections"),
        "enabled_modules": get_enabled_modules(db),
        "active_tab": "",
        "last_backup_label": get_setting(db, "last_backup_at", "Not yet run"),
        "message": None,
        "error": None,
    }
    if not verify_password(current_password, current_user.password_hash):
        ctx["error"] = "Current password is incorrect."
        return request.app.state.templates.TemplateResponse(request, "profile.html", ctx, status_code=400)
    if len(new_password) < 8:
        ctx["error"] = "New password must be at least 8 characters."
        return request.app.state.templates.TemplateResponse(request, "profile.html", ctx, status_code=400)

    current_user.password_hash = hash_password(new_password)
    revoke_all_user_sessions(db, current_user.id)
    db.commit()

    config = request.app.state.config
    client_ip = request.client.host if request.client else "unknown"
    new_token = create_user_session(
        db,
        current_user,
        max_age_seconds=config.session_max_age_seconds,
        ip_address=client_ip,
        user_agent=request.headers.get("user-agent"),
    )
    ctx["message"] = "Password updated. All other sessions have been signed out."
    response = request.app.state.templates.TemplateResponse(request, "profile.html", ctx)
    response.set_cookie(
        key=config.session_cookie_name,
        value=new_token,
        max_age=config.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return response
