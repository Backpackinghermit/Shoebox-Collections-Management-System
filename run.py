"""Single-command launcher for the Collections Database (with optional system tray icon)."""

from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

import uvicorn

from app.config import load_config
from app.services.network_service import ensure_self_signed_cert
from app.services.setup_service import detect_lan_ips, get_setting


def _probe_local_port(port: int, *, use_https: bool = False) -> str:
    """Inspect 127.0.0.1:<port> and return 'free', 'shoebox', or 'other'."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        if sock.connect_ex(("127.0.0.1", port)) != 0:
            return "free"

    schemes = ("https", "http") if use_https else ("http", "https")
    for probe_scheme in schemes:
        url = f"{probe_scheme}://127.0.0.1:{port}/health"
        ctx = ssl._create_unverified_context() if probe_scheme == "https" else None
        try:
            with urllib.request.urlopen(url, timeout=1.5, context=ctx) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read(4096).decode("utf-8"))
                    if isinstance(payload, dict) and payload.get("app") == "shoebox":
                        return "shoebox"
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            continue
    return "other"


def _open_browser_when_ready(url: str) -> None:
    time.sleep(1.0)
    try:
        webbrowser.open(url)
    except Exception:
        pass


def _redirect_windowless_logs(data_dir: Path) -> None:
    """When running as a windowless frozen executable (console=False), route stdout/stderr to app.log."""
    if getattr(sys, "frozen", False) and (sys.stdout is None or sys.stderr is None):
        log_path = data_dir / "app.log"
        log_fh = log_path.open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_fh  # type: ignore[assignment]
        if sys.stderr is None:
            sys.stderr = log_fh  # type: ignore[assignment]


def _build_tray_icon_image():
    """Load the Shoebox tray icon (or draw it with Pillow as a fallback)."""
    from PIL import Image, ImageDraw
    from app.config import get_bundle_root

    png_path = get_bundle_root() / "app" / "static" / "img" / "shoebox-256.png"
    if png_path.is_file():
        return Image.open(png_path).resize((64, 64))

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([4, 4, 60, 60], radius=14, fill=(31, 95, 91, 255))
    draw.rounded_rectangle([11, 18, 53, 28], radius=3, fill=(248, 250, 252, 255))
    draw.rounded_rectangle([14, 29, 50, 49], radius=2, fill=(226, 232, 240, 255))
    draw.rounded_rectangle([23, 34, 41, 43], radius=2, fill=(31, 95, 91, 255))
    draw.rounded_rectangle([25, 36, 39, 41], radius=1, fill=(254, 243, 199, 255))
    return img


_WINDOWS_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_WINDOWS_RUN_VALUE = "Shoebox"


def _load_winreg(winreg_mod=None):
    if winreg_mod is not None:
        return winreg_mod
    if sys.platform != "win32":
        return None
    try:
        import winreg  # type: ignore[import-not-found]
        return winreg
    except ImportError:
        return None


def _get_windows_autostart_enabled(winreg_mod=None) -> bool:
    """Return True if Shoebox is registered under HKCU Run for automatic sign-in startup."""
    wr = _load_winreg(winreg_mod)
    if wr is None:
        return False
    try:
        with wr.OpenKey(wr.HKEY_CURRENT_USER, _WINDOWS_RUN_KEY, 0, wr.KEY_READ) as key:
            val, _ = wr.QueryValueEx(key, _WINDOWS_RUN_VALUE)
            return bool(str(val or "").strip())
    except (FileNotFoundError, OSError):
        return False


def _set_windows_autostart(
    enabled: bool,
    exe_path: str | None = None,
    winreg_mod=None,
) -> bool:
    """Enable or disable per-user Windows sign-in startup for Shoebox."""
    wr = _load_winreg(winreg_mod)
    if wr is None:
        return False
    try:
        with wr.OpenKey(wr.HKEY_CURRENT_USER, _WINDOWS_RUN_KEY, 0, wr.KEY_SET_VALUE) as key:
            if enabled:
                target_exe = exe_path or sys.executable
                wr.SetValueEx(key, _WINDOWS_RUN_VALUE, 0, wr.REG_SZ, f'"{target_exe}" --no-browser')
                return True
            try:
                wr.DeleteValue(key, _WINDOWS_RUN_VALUE)
            except FileNotFoundError:
                pass
            return False
    except OSError:
        return _get_windows_autostart_enabled(wr)


def _run_with_system_tray(
    server: uvicorn.Server,
    *,
    local_url: str,
    port: int,
    inst_name: str,
) -> bool:
    """Run Uvicorn in a background thread and show a taskbar/system-tray icon on the main thread.

    Returns True if the tray ran cleanly, or False if tray is unavailable in this environment.
    """
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    try:
        import pystray
    except Exception:
        return False

    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    def _on_open(_icon, _item) -> None:
        try:
            webbrowser.open(local_url)
        except Exception:
            pass

    def _on_toggle_autostart(_icon, _item) -> None:
        _set_windows_autostart(not _get_windows_autostart_enabled())

    def _on_quit(icon, _item) -> None:
        server.should_exit = True
        icon.stop()

    menu_items = [
        pystray.MenuItem("Open Shoebox", _on_open, default=True),
        pystray.MenuItem(f"Running on port {port}", None, enabled=False),
    ]
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        menu_items.append(pystray.Menu.SEPARATOR)
        menu_items.append(
            pystray.MenuItem(
                "Start automatically when I sign in",
                _on_toggle_autostart,
                checked=lambda _item: _get_windows_autostart_enabled(),
            )
        )
    menu_items.extend([pystray.Menu.SEPARATOR, pystray.MenuItem("Quit", _on_quit)])
    menu = pystray.Menu(*menu_items)

    try:
        icon = pystray.Icon(
            "shoebox",
            _build_tray_icon_image(),
            f"Shoebox — {inst_name} (port {port})",
            menu,
        )
        icon.run()
    except Exception:
        # Tray failed to initialize; keep server running in foreground until exit
        server_thread.join()
        return True

    server.should_exit = True
    server_thread.join(timeout=5.0)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Collections Database web application.")
    parser.add_argument("--host", default=None, help="Bind address (default: saved setting or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Port number (default: saved setting or 8000)")
    parser.add_argument("--data-dir", default=None, help="Path to collection data directory")
    parser.add_argument("--https", action="store_true", help="Enable HTTPS using local self-signed certificate")
    parser.add_argument("--no-browser", action="store_true", help="Do not open browser automatically")
    parser.add_argument("--no-tray", action="store_true", help="Run without system tray icon")
    args = parser.parse_args()

    cfg = load_config(args.data_dir)
    _redirect_windowless_logs(cfg.data_dir)

    from app.main import create_app

    fastapi_app = create_app(cfg.data_dir)

    with fastapi_app.state.session_factory() as db:
        saved_lan = get_setting(db, "lan_enabled", "false").lower() == "true"
        saved_host = "0.0.0.0" if saved_lan else get_setting(db, "bind_host", cfg.default_host)
        try:
            saved_port = int(get_setting(db, "port", str(cfg.default_port)) or cfg.default_port)
        except ValueError:
            saved_port = cfg.default_port
        saved_https = get_setting(db, "https_enabled", "false").lower() == "true"
        preferred_ip = get_setting(db, "preferred_lan_ip", "").strip()
        inst_name = get_setting(db, "institution_name", "Collections Database")

    host = args.host or saved_host or cfg.default_host
    port = args.port or saved_port or cfg.default_port
    use_https = bool(args.https or saved_https)
    scheme = "https" if use_https else "http"

    ssl_kwargs: dict[str, str] = {}
    if use_https:
        cert_info = ensure_self_signed_cert(cfg, institution_name=inst_name)
        ssl_kwargs["ssl_certfile"] = cert_info["cert_path"]
        ssl_kwargs["ssl_keyfile"] = cert_info["key_path"]

    local_url = f"{scheme}://127.0.0.1:{port}"
    port_state = _probe_local_port(port, use_https=use_https)
    if port_state == "shoebox":
        print(f"Collections Database is already running at {local_url}")
        if not args.no_browser:
            try:
                webbrowser.open(local_url)
            except Exception:
                pass
        return
    if port_state == "other":
        print(
            f"Error: Port {port} is already in use by another program. "
            "Stop that service or launch Shoebox with --port <PORT>.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    hostname = socket.gethostname() or "localhost"
    print("Collections Database starting...")
    print(f"Data directory: {cfg.data_dir}")
    print(f"Local URL:      {local_url}")
    if host == "0.0.0.0":
        lan_ips = detect_lan_ips()
        ordered_ips = ([preferred_ip] if preferred_ip in lan_ips else []) + [
            ip for ip in lan_ips if ip != preferred_ip
        ]
        for ip in ordered_ips:
            print(f"LAN URL:        {scheme}://{ip}:{port}")
        print(f"Hostname URL:   {scheme}://{hostname}:{port}")

    if not args.no_browser:
        threading.Thread(target=_open_browser_when_ready, args=(local_url,), daemon=True).start()

    uv_config = uvicorn.Config(
        fastapi_app,
        host=host,
        port=port,
        reload=False,
        log_config=None if getattr(sys, "frozen", False) else uvicorn.config.LOGGING_CONFIG,
        **ssl_kwargs,
    )
    server = uvicorn.Server(uv_config)

    # Use system tray when running as a packaged executable (or unless --no-tray is passed)
    use_tray = (not args.no_tray) and getattr(sys, "frozen", False)
    if use_tray and _run_with_system_tray(server, local_url=local_url, port=port, inst_name=inst_name):
        return

    server.run()


if __name__ == "__main__":
    main()
