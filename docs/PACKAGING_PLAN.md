# Executable Packaging Proposal (Plan Only)

> **Status:** Design & engineering proposal only (deferred from v1 implementation per `docs/IMPLEMENTATION_PLAN.md`). No build scripts or bundler dependencies have been added to the runtime codebase yet.

---

## 1. Goal & Non-Technical Install Target

Small museums and historical societies without IT staff should be able to install and run the Collections Database without installing Python, opening a terminal, or creating a virtual environment:

1. **One download** per operating system (Windows 10/11 `x64`, macOS `arm64`/`x86_64`, Linux `x86_64`).
2. **Double-click to start:** Starts the local SQLite + FastAPI/Uvicorn server, runs any pending Alembic schema migrations automatically, and opens the default browser to `http://127.0.0.1:8000` (or `/setup` on first launch).
3. **Safe, zero-data-loss upgrades:** Replacing the application executable with a newer release must **never** touch or overwrite the institution's `collections.db`, `media/`, `backups/`, or `certs/`.

Because we purposefully avoided Node.js build steps, Docker, Redis, external databases, and system C libraries outside prebuilt Python wheels (`argon2-cffi`, `Pillow`, `cryptography`, `openpyxl`, `qrcode`, `charset-normalizer`), the current codebase is 100% ready for self-contained Python freezing.

---

## 2. Bundler Choice & Tradeoffs

| Option | Startup Speed | Antivirus / OS Friction | Build Complexity | Recommendation |
| :--- | :--- | :--- | :--- | :--- |
| **PyInstaller (`--onedir`)** + OS installer/archive | **Fast (< 0.5 s)** — files already unpacked on disk | **Low** — standard directory layout (`CollectionsDatabase.exe` + `_internal/`) | **Low** — mature hooks for FastAPI, SQLAlchemy, Pillow, `cryptography`, `argon2-cffi` | **Recommended** |
| **PyInstaller (`--onefile`)** | Slow (3–8 s) — unpacks ~65 MB to `%TEMP%` on every launch | Medium/High — self-extracting `%TEMP%` binaries frequently trigger Windows SmartScreen / AV false positives; temp cleanup risks if `%TEMP%` cleaner runs while server is up | Low | Not recommended for long-running local servers |
| **Nuitka** | Fast | Low | High — requires full C compiler toolchains across all 3 OSes and longer CI builds with minimal benefit for an I/O-bound SQLite web app | Overkill |
| **BeeWare Briefcase** | Fast | Low | Medium — opinionated GUI wrapper conventions | Good secondary option if native GUI chrome is desired later |

**Decision proposed:** Package with **PyInstaller in `--onedir` mode**, distributed as:
- **Windows:** Signed Inno Setup installer (`CollectionsDatabase-Setup-x64.exe`, user-mode install requiring **no Administrator rights** by installing to `%LOCALAPPDATA%\Programs\CollectionsDatabase`) plus a portable `.zip` option.
- **macOS:** `.app` bundle (`Collections Database.app`) packaged inside a drag-to-Applications `.dmg`.
- **Linux:** Self-contained `.tar.gz` (with a `.desktop` launcher file) and optional `.AppImage`.

---

## 3. Required Minor Code Hooks When Implementing Packaging

Only three small, non-breaking adjustments will be needed when implementing the build:

### 3.1 Frozen Asset Path Helper (`sys._MEIPASS`)
In frozen PyInstaller builds, bundled read-only files (`app/templates/`, `app/static/`, `alembic.ini`, `migrations/`) reside under `Path(getattr(sys, "_MEIPASS", ...))`:

- Add a 6-line helper `get_bundle_root() -> Path` in `app/config.py`:
  - When `getattr(sys, "frozen", False)` is `True`: returns `Path(sys._MEIPASS)`.
  - Otherwise (source/dev mode): returns `Path(__file__).resolve().parent.parent`.
- Update `run_migrations()` and `create_app()` in `app/main.py` to resolve `alembic.ini`, `migrations/`, `app/templates/`, and `app/static/` relative to `get_bundle_root()`.
- Pass the FastAPI `app` object directly (`uvicorn.run(fastapi_app, ...)`) rather than an import string—**already done** in `run.py`!

### 3.2 Upgrade-Safe Default Data Directory
In source mode, `./data` inside the repo is convenient. In a frozen app installed under `Applications` or `Program Files`, the app bundle directory is read-only and replaced on upgrade. When `sys.frozen` is `True` and neither `--data-dir` nor `COLLECTIONS_DATA_DIR` is specified:

1. **Portable mode check first:** If a `portable_data/` folder exists next to the executable (e.g., on a museum USB/shared folder), use it.
2. **Standard per-user OS data directory:**
   - **Windows:** `%LOCALAPPDATA%\CollectionsDatabase\data`
   - **macOS:** `~/Library/Application Support/CollectionsDatabase/data`
   - **Linux:** `${XDG_DATA_HOME:-~/.local/share}/collections-database/data`

### 3.3 Single-Instance Lock & Log File Redirection
Non-technical users frequently double-click an icon a second time simply to re-open the browser window:
- **Smart second-launch behavior:** Before binding Uvicorn, check if `127.0.0.1:<configured_port>/health` already responds with `{"status": "ok"}` (verified via a PID/port lockfile `data/.server.lock`). If the server is **already running**, simply open the user's browser to the running URL and exit cleanly (`0`) instead of crashing with `Address already in use`!
- **File logging when windowless (`console=False`):** Route stdout/stderr and Uvicorn access/error logs to a rotating file (`data/logs/collections.log`, 5 MB × 3 backups via `logging.handlers.RotatingFileHandler`) because `pythonw` / GUI bundles on Windows have `sys.stdout = None` unless redirected (which otherwise crashes Uvicorn's default TTY formatter—set `log_config=None` or file handler).

---

## 4. PyInstaller Specification Outline (`packaging/collections.spec`)

- **Entrypoint:** `run.py`
- **Bundled data files (`datas`):**
  - `("app/templates", "app/templates")`
  - `("app/static", "app/static")`
  - `("alembic.ini", ".")`
  - `("migrations", "migrations")`
- **Hidden imports (`hiddenimports`):**
  - `uvicorn.logging`, `uvicorn.loops.auto`, `uvicorn.protocols.http.auto`, `uvicorn.lifespan.on`
  - `sqlalchemy.dialects.sqlite`
  - `argon2`, `_argon2_cffi_bindings`
  - `PIL._tkinter_finder` (excluded) / `PIL.Image`, `PIL.ImageOps`
  - `openpyxl`, `charset_normalizer`, `qrcode.image.svg`, `cryptography`
- **Exclusions (`excludes`):** `tkinter`, `matplotlib`, `scipy`, `numpy`, `pytest` (keeps bundle size lean at ~45–60 MB compressed).

---

## 5. Stopping & Monitoring the App Without a Terminal

When launched by double-clicking on Windows or macOS:
- **Phase A (Minimal zero-dependency console window):** Keep a clean, friendly status console window titled *"Collections Database Server — Keep minimized while in use"* printing the local URL, LAN URL, data folder path, and *"Close this window or press Ctrl+C to stop the database safely."* Non-technical staff immediately understand whether the database is running because it appears in their taskbar/Dock.
- **Phase B (Optional polish):** Add a lightweight cross-platform system-tray icon (`pystray`, using our already-installed `Pillow` for the icon bitmap) with three menu items: **Open Collection in Browser**, **Open Data & Backups Folder**, and **Quit Collections Database**.

---

## 6. Code Signing, macOS Gatekeeper & Windows SmartScreen

Unsigned executables downloaded from the internet trigger scary OS warnings for non-technical museum staff:

- **Windows:** Sign both `CollectionsDatabase.exe` and the Inno Setup installer `.exe` using an **Authenticode Code Signing Certificate** (e.g., Azure Trusted Signing or DigiCert OV/EV token) via `signtool.exe` in CI so Windows SmartScreen trusts the binary.
- **macOS:**
  1. Sign all bundled `.so`/`.dylib` binaries and the `.app` bundle with an **Apple Developer ID Application** certificate (`codesign --deep --force --options runtime --sign ...`).
  2. Submit the `.dmg` to Apple's notarization service (`xcrun notarytool submit --wait`) and staple the ticket (`xcrun stapler staple`) so macOS Gatekeeper opens it on double-click without *"unidentified developer"* blocks.

---

## 7. Automated CI Build & Smoke-Test Matrix

Build natively on each target OS in GitHub Actions (`windows-latest`, `macos-14`, `ubuntu-24.04`)—PyInstaller does not cross-compile across OSes:

1. Set up Python 3.12 and install `requirements.txt` + pinned `pyinstaller`.
2. Run `pytest` to gate the build.
3. Run `pyinstaller packaging/collections.spec`.
4. **Automated frozen binary smoke test on every OS runner:**
   - Launch the frozen executable in the background with `--data-dir <temp_dir> --port 18765 --no-browser`.
   - Poll `http://127.0.0.1:18765/health` until `200 OK` (verifying `alembic.ini` and `migrations/` ran cleanly inside the frozen bundle).
   - `GET /setup` and verify `200 OK` (verifying Jinja2 `templates/` and `static/` mounted cleanly).
   - Terminate process cleanly and verify exit code.
5. Package into `.exe`/`.zip` (Windows), `.dmg` (macOS), and `.tar.gz` (Linux) release artifacts with SHA-256 checksum files.
