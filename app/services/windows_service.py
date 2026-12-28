"""One-click Windows always-on background service promotion and removal (via UAC)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import AppConfig
from app.models import User
from app.services.audit_service import log_audit_event
from app.services.setup_service import set_setting

SERVICE_TASK_NAME = "ShoeboxServer"
FIREWALL_RULE_NAME = "Shoebox Server"


def is_windows_packaged() -> bool:
    """Return True when running as a frozen Windows executable."""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def _ps_single_quote(value: str) -> str:
    """Safely wrap a literal value in PowerShell single quotes."""
    return "'" + value.replace("'", "''") + "'"


def get_windows_service_status() -> dict[str, Any]:
    """Inspect whether the ShoeboxServer scheduled task is installed and running."""
    if not is_windows_packaged():
        return {
            "supported": False,
            "installed": False,
            "running": False,
            "task_name": SERVICE_TASK_NAME,
        }

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["schtasks.exe", "/Query", "/TN", SERVICE_TASK_NAME, "/FO", "LIST"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError):
        return {
            "supported": True,
            "installed": False,
            "running": False,
            "task_name": SERVICE_TASK_NAME,
        }

    installed = proc.returncode == 0
    running = False
    if installed:
        for line in proc.stdout.splitlines():
            if line.strip().lower().startswith("status:") and "running" in line.lower():
                running = True
                break

    return {
        "supported": True,
        "installed": installed,
        "running": running,
        "task_name": SERVICE_TASK_NAME,
    }


def build_install_service_script(
    *,
    exe_path: Path,
    data_dir: Path,
    handoff_pid: int | None = None,
) -> str:
    """Build an elevated PowerShell script registering ShoeboxServer against `data_dir` in place."""
    exe_lit = _ps_single_quote(str(exe_path))
    data_lit = _ps_single_quote(str(data_dir))
    task_lit = _ps_single_quote(SERVICE_TASK_NAME)
    fw_lit = _ps_single_quote(FIREWALL_RULE_NAME)

    lines = [
        "$ErrorActionPreference = 'Stop'",
        f"$exe = {exe_lit}",
        f"$dataDir = {data_lit}",
        f"$taskName = {task_lit}",
        f"$fwName = {fw_lit}",
        '$argStr = \'--no-browser --no-tray --data-dir "\' + $dataDir + \'"\'',
        "$action = New-ScheduledTaskAction -Execute $exe -Argument $argStr",
        "$trigger = New-ScheduledTaskTrigger -AtStartup",
        "$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest",
        "$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Seconds 0) "
        "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew "
        "-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)",
        "Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger "
        "-Principal $principal -Settings $settings -Force | Out-Null",
        "$ErrorActionPreference = 'Continue'",
        '& netsh.exe advfirewall firewall delete rule "name=$fwName" | Out-Null',
        "$ErrorActionPreference = 'Stop'",
        '& netsh.exe advfirewall firewall add rule "name=$fwName" dir=in action=allow "program=$exe" profile=private,domain enable=yes | Out-Null',
        "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }",
    ]
    if handoff_pid is not None and handoff_pid > 0:
        handoff_cmd = (
            f"Start-Sleep -Seconds 3; "
            f"Stop-Process -Id {int(handoff_pid)} -Force -ErrorAction SilentlyContinue; "
            f"Start-Sleep -Milliseconds 500; "
            f"Start-ScheduledTask -TaskName {task_lit}"
        )
        lines.append(
            f"Start-Process -FilePath 'powershell.exe' -WindowStyle Hidden "
            f"-ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', {_ps_single_quote(handoff_cmd)})"
        )
    else:
        lines.append("Start-ScheduledTask -TaskName $taskName")
    return "\n".join(lines) + "\n"


def build_uninstall_service_script() -> str:
    """Build an elevated PowerShell script removing ShoeboxServer and its Windows Firewall rule."""
    task_lit = _ps_single_quote(SERVICE_TASK_NAME)
    fw_lit = _ps_single_quote(FIREWALL_RULE_NAME)
    return "\n".join(
        [
            "$ErrorActionPreference = 'Continue'",
            f"$taskName = {task_lit}",
            f"$fwName = {fw_lit}",
            "Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue",
            "Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue",
            '& netsh.exe advfirewall firewall delete rule "name=$fwName" | Out-Null',
            "exit 0",
        ]
    ) + "\n"


def _run_elevated_ps_script(script_text: str, *, work_dir: Path) -> None:
    """Write `script_text` to a temp file and run it elevated via Windows UAC (ShellExecuteExW)."""
    import ctypes
    from ctypes import wintypes

    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    SW_HIDE = 0
    ERROR_CANCELLED = 1223
    WAIT_OBJECT_0 = 0

    class _SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", wintypes.ULONG),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIconOrMonitor", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    fd, raw_path = tempfile.mkstemp(prefix="shoebox_svc_", suffix=".ps1", dir=str(work_dir))
    script_path = Path(raw_path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(script_text)

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        info = _SHELLEXECUTEINFOW()
        info.cbSize = ctypes.sizeof(info)
        info.fMask = SEE_MASK_NOCLOSEPROCESS
        info.hwnd = None
        info.lpVerb = "runas"
        info.lpFile = "powershell.exe"
        info.lpParameters = f'-NoProfile -ExecutionPolicy Bypass -File "{script_path}"'
        info.lpDirectory = str(work_dir)
        info.nShow = SW_HIDE

        if not shell32.ShellExecuteExW(ctypes.byref(info)):
            err = ctypes.get_last_error()
            if err == ERROR_CANCELLED:
                raise PermissionError("Administrator permission was cancelled — no changes were made.")
            raise RuntimeError(f"Could not launch elevated PowerShell helper (Windows error {err}).")

        h_proc = info.hProcess
        if h_proc:
            try:
                wait_res = kernel32.WaitForSingleObject(h_proc, 60_000)
                if wait_res != WAIT_OBJECT_0:
                    raise RuntimeError("Timed out waiting for Windows background service setup to finish.")
                exit_code = wintypes.DWORD(0)
                if kernel32.GetExitCodeProcess(h_proc, ctypes.byref(exit_code)) and exit_code.value != 0:
                    raise RuntimeError(f"Background service setup exited with code {exit_code.value}.")
            finally:
                kernel32.CloseHandle(h_proc)
    finally:
        script_path.unlink(missing_ok=True)


def enable_windows_background_service(
    db: Session,
    config: AppConfig,
    *,
    actor: User,
) -> None:
    """Promote this Windows install to an always-on SYSTEM service using the current data dir in place."""
    if not is_windows_packaged():
        raise ValueError(
            "Always-on background service management is only available in the installed Windows desktop app."
        )

    script = build_install_service_script(
        exe_path=Path(sys.executable).resolve(),
        data_dir=config.data_dir.resolve(),
        handoff_pid=os.getpid(),
    )
    _run_elevated_ps_script(script, work_dir=config.data_dir)

    set_setting(db, "lan_enabled", "true", user_id=actor.id)
    set_setting(db, "bind_host", "0.0.0.0", user_id=actor.id)
    log_audit_event(
        db,
        user=actor,
        entity_type="settings",
        entity_id="windows_service",
        action="update",
        summary=f"Enabled Windows always-on background service ({SERVICE_TASK_NAME})",
    )
    db.commit()


def disable_windows_background_service(
    db: Session,
    config: AppConfig,
    *,
    actor: User,
) -> None:
    """Remove the ShoeboxServer scheduled task and Windows Firewall rule via UAC."""
    if not is_windows_packaged():
        raise ValueError(
            "Always-on background service management is only available in the installed Windows desktop app."
        )

    script = build_uninstall_service_script()
    _run_elevated_ps_script(script, work_dir=config.data_dir)

    log_audit_event(
        db,
        user=actor,
        entity_type="settings",
        entity_id="windows_service",
        action="update",
        summary=f"Removed Windows always-on background service ({SERVICE_TASK_NAME})",
    )
    db.commit()
