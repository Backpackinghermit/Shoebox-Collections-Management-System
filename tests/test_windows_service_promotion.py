"""Tests for one-click Windows always-on background service promotion and removal in Settings."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import _is_blocked_in_demo_mode
from app.models import AuditLog
from app.services import windows_service as ws
from app.services.setup_service import get_setting


def _bootstrap(client: TestClient) -> None:
    r = client.post(
        "/setup",
        data={
            "institution_name": "Pinecone Museum",
            "admin_username": "admin",
            "admin_display_name": "Ada Admin",
            "admin_password": "admin-password-123",
            "backup_frequency": "manual",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_build_install_and_uninstall_scripts_escape_paths_and_set_flags() -> None:
    exe = Path(r"C:\Users\O'Connor\AppData\Local\Programs\Shoebox\Shoebox.exe")
    data = Path(r"C:\Users\O'Connor\AppData\Local\Shoebox")
    install_script = ws.build_install_service_script(exe_path=exe, data_dir=data, handoff_pid=4321)

    assert "O''Connor" in install_script
    assert "--no-browser --no-tray --data-dir" in install_script
    assert "ExecutionTimeLimit (New-TimeSpan -Seconds 0)" in install_script
    assert "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries" in install_script
    assert "profile=private,domain" in install_script
    assert "Stop-Process -Id 4321" in install_script
    assert "Start-ScheduledTask -TaskName ''ShoeboxServer''" in install_script

    uninstall_script = ws.build_uninstall_service_script()
    assert "Unregister-ScheduledTask" in uninstall_script
    assert "ShoeboxServer" in uninstall_script
    assert "advfirewall firewall delete rule" in uninstall_script
    assert "Shoebox Server" in uninstall_script


def test_service_routes_hidden_and_rejected_when_not_windows_packaged(client: TestClient) -> None:
    _bootstrap(client)

    page = client.get("/settings").text
    assert "Always-on background server (Windows)" not in page

    r_en = client.post("/settings/service/enable", follow_redirects=False)
    assert r_en.status_code == 303
    assert "err=" in r_en.headers["location"]

    r_dis = client.post("/settings/service/disable", follow_redirects=False)
    assert r_dis.status_code == 303
    assert "err=" in r_dis.headers["location"]


def test_service_promotion_enable_cancel_disable_and_permissions(
    client: TestClient,
    app_instance,
    monkeypatch,
) -> None:
    _bootstrap(client)
    captured_scripts: list[str] = []

    monkeypatch.setattr(ws, "is_windows_packaged", lambda: True)
    monkeypatch.setattr(
        "app.routers.settings.get_windows_service_status",
        lambda: {"supported": True, "installed": False, "running": False, "task_name": "ShoeboxServer"},
    )
    monkeypatch.setattr(
        ws,
        "_run_elevated_ps_script",
        lambda script_text, work_dir: captured_scripts.append(script_text),
    )

    # 1. Settings page shows enable button when not installed
    page_off = client.get("/settings").text
    assert "Always-on background server (Windows)" in page_off
    assert "Enable always-on background service…" in page_off
    assert "On-demand desktop mode" in page_off

    # 2. Enabling calls elevated helper with current data_dir in place, sets lan_enabled=true, logs audit
    r_en = client.post("/settings/service/enable", follow_redirects=False)
    assert r_en.status_code == 303
    assert r_en.headers["location"] == "/settings?msg=service_enabled"
    assert len(captured_scripts) == 1
    expected_data_dir = str(app_instance.state.config.data_dir.resolve()).replace("'", "''")
    assert expected_data_dir in captured_scripts[0]

    with app_instance.state.session_factory() as db:
        assert get_setting(db, "lan_enabled", "false") == "true"
        assert get_setting(db, "bind_host", "127.0.0.1") == "0.0.0.0"
        logs = db.execute(select(AuditLog).where(AuditLog.entity_id == "windows_service")).scalars().all()
        assert any("Enabled Windows always-on background service" in lg.summary for lg in logs)

    # 3. Reset lan_enabled=false and simulate UAC cancellation -> error redirect, setting stays false
    with app_instance.state.session_factory() as db:
        from app.services.setup_service import set_setting

        set_setting(db, "lan_enabled", "false")
        set_setting(db, "bind_host", "127.0.0.1")
        db.commit()

    def _cancel_uac(_script: str, work_dir: Path) -> None:
        raise PermissionError("Administrator permission was cancelled — no changes were made.")

    monkeypatch.setattr(ws, "_run_elevated_ps_script", _cancel_uac)
    r_cancel = client.post("/settings/service/enable", follow_redirects=False)
    assert r_cancel.status_code == 303
    assert "cancelled" in r_cancel.headers["location"].lower()
    with app_instance.state.session_factory() as db:
        assert get_setting(db, "lan_enabled", "false") == "false"

    # 4. When installed, Settings shows Remove button and disable executes uninstall script
    monkeypatch.setattr(
        "app.routers.settings.get_windows_service_status",
        lambda: {"supported": True, "installed": True, "running": True, "task_name": "ShoeboxServer"},
    )
    page_on = client.get("/settings").text
    assert "Always-on service active" in page_on
    assert "Remove always-on background service…" in page_on

    uninstalled: list[str] = []
    monkeypatch.setattr(ws, "_run_elevated_ps_script", lambda script_text, work_dir: uninstalled.append(script_text))
    r_dis = client.post("/settings/service/disable", follow_redirects=False)
    assert r_dis.status_code == 303
    assert r_dis.headers["location"] == "/settings?msg=service_disabled"
    assert len(uninstalled) == 1
    assert "Unregister-ScheduledTask" in uninstalled[0]
    with app_instance.state.session_factory() as db:
        logs = db.execute(select(AuditLog).where(AuditLog.entity_id == "windows_service")).scalars().all()
        assert any("Removed Windows always-on background service" in lg.summary for lg in logs)

    # 5. Non-admin users are denied; demo mode blocks service endpoints
    assert _is_blocked_in_demo_mode("POST", "/settings/service/enable") is True
    assert _is_blocked_in_demo_mode("POST", "/settings/service/disable") is True
    client.post(
        "/settings/users/create",
        data={
            "username": "editor1",
            "display_name": "Ed Editor",
            "password": "editor-password-123",
            "role": "user",
        },
    )
    client.post("/logout")
    client.post("/login", data={"username": "editor1", "password": "editor-password-123"})
    assert client.post("/settings/service/enable", follow_redirects=False).status_code == 403
    assert client.post("/settings/service/disable", follow_redirects=False).status_code == 403
