# Collections Database for Small Cultural Institutions

A standalone, local-first collections management database built for small museums, historical societies, and community archives moving up from spreadsheets—without subscription fees, cloud dependencies, or dedicated IT staff.

For non-technical installation, multi-computer office Wi-Fi/LAN setup, firewall prompts, automatic startup, remote VPN access, backups, and troubleshooting, read the **[Plain-Language Install & Operations Guide](docs/INSTALL_GUIDE.md)**.

---

## Why This Exists

Small institutions outgrow spreadsheets as accession numbers collide, location histories get overwritten, and photos sit in disconnected folders. Yet systems like CollectiveAccess or CollectionSpace often require specialist server administration or complex workflows, while web-publishing platforms like Omeka focus on public exhibits rather than core registrar fundamentals.

This application is a deliberate **"next step up from a spreadsheet"**:

- **Local web app, zero cloud accounts:** Runs on one computer in your building; up to ~10 colleagues on the same local network open it in their browsers. Works 100% offline with zero telemetry and zero external CDN requests.
- **Spreadsheet-familiar catalog:** Live debounced search across core and custom metadata fields, column-header sort & filter popovers, multi-row checkboxes, saved views, and custom lists.
- **Safe concurrent editing:** SQLite in WAL mode (`PRAGMA journal_mode=WAL`, `PRAGMA foreign_keys=ON`) with atomic optimistic locking (`version` compare-and-swap) so two staff members never overwrite each other silently.
- **Disk-backed media:** Photos, generated 240×240 thumbnails, and PDF/Word documents live as regular files inside a portable `data/media/` folder—never as binary blobs inside SQLite.
- **First-class spreadsheet import & export:** CSV/TSV/XLSX import wizard with encoding/header detection, fuzzy column mapping, reusable mapping templates, inline custom-field creation, row-level validation + downloadable error CSV, dry-run modes (`skip`, `update`, `create_new`), single-transaction commit, and one-click **Undo Import**. Full CSV (UTF-8 BOM) and XLSX export anytime so you are never locked in.
- **Toggleable optional modules:** **Exhibitions** and **Loans** (unified outgoing & incoming loan tracking) can be turned on or off by an administrator. Toggling a module off only hides its UI and excludes it from search—data stays untouched in SQLite and in every backup.
- **Self-contained backups & guided restore:** One-button and scheduled (`daily` / `weekly`) `.zip` backups containing a WAL-consistent SQLite snapshot, the entire `media/` folder, and a SHA-256 `manifest.json`, paired with checksum-verified guided restore.

---

## Quick Start (Linux, macOS, Windows)

Requires **Python 3.12 or newer** (no Node.js, Docker, or external database server required).

### Linux / macOS

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python run.py
```

### Windows (PowerShell)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python run.py
```

On first launch, `run.py` creates the `data/` folder, runs Alembic database migrations automatically, opens your browser to `http://127.0.0.1:8000/setup`, and walks you through the **First-Run Setup Wizard** (institution name, first administrator account, optional modules, and backup schedule).

### Launcher Options & Environment Variables

```bash
.venv/bin/python run.py --help
```

| Flag / Env Var | Default | Purpose |
| :--- | :--- | :--- |
| `--data-dir` / `COLLECTIONS_DATA_DIR` | `./data` | Path to the portable collection folder (`collections.db`, `media/`, `backups/`, `certs/`) |
| `--host` / `COLLECTIONS_HOST` | Saved setting or `127.0.0.1` | Bind address (`127.0.0.1` local only, or `0.0.0.0` when LAN sharing is enabled in Settings) |
| `--port` / `COLLECTIONS_PORT` | Saved setting or `8000` | HTTP/HTTPS listening port |
| `--https` | Saved setting (`false`) | Serve over HTTPS using the on-demand local self-signed certificate in `data/certs/` |
| `--no-browser` | `false` | Start the server without opening a browser tab automatically |
| `COLLECTIONS_SECRET_KEY` | Auto-generated in `data/.secret_key` | Override session-signing secret |

---

## Managed Collection Folder Layout

Everything belonging to your institution lives inside one folder (`./data` by default):

```text
data/
├── collections.db        # SQLite database (WAL mode, Alembic-versioned schema)
├── .secret_key           # Local session-signing key (0600 permissions)
├── media/
│   ├── images/           # Original uploaded object photos
│   ├── thumbs/           # Generated 240x240 PNG thumbnails
│   └── docs/             # Attached object & loan documents (PDF, DOCX, etc.)
├── backups/              # Automatic scheduled backups & pre-restore/pre-erase safety snapshots
└── certs/                # Optional on-demand self-signed HTTPS certificate (cert.pem, key.pem)
```

---

## Network Sharing, HTTPS & Remote Access Summary

- **Local-only by default:** Binds to `127.0.0.1:8000` until an administrator enables **"Allow other computers on this network"** (`0.0.0.0`) under **Settings → General**.
- **Connect other computers panel:** Displays copyable LAN IP and hostname URLs alongside a locally generated SVG QR code (with an interface selector when multiple network adapters exist).
- **Optional HTTPS:** Generates a 2048-bit RSA self-signed certificate covering `localhost`, `127.0.0.1`, hostname, and detected LAN IPs. Because it is self-signed locally without a third-party CA, browsers show a one-time certificate warning on each client device; verify the SHA-256 fingerprint shown in **Settings → General** before proceeding.
- **Remote access:** **Never** forward router ports or expose the app directly to the public internet. For off-site access (working from home or an off-site storage annex), use a private mesh VPN such as **Tailscale**—see [docs/INSTALL_GUIDE.md](docs/INSTALL_GUIDE.md#8-reaching-the-collection-remotely-use-tailscale--never-port-forward).

---

## Demo Data, Tests & 20,000-Object Benchmark

```bash
# Seed ~200 realistic sample objects across museum categories with placeholder PNGs & thumbnails
.venv/bin/python scripts/seed_demo.py --count 200

# Run the full automated pytest suite (migrations, auth, CRUD, locking, modules, import/undo, backup/restore, accessibility, 20k perf, WAL concurrency)
.venv/bin/python -m pytest -v

# Run the standalone 20,000-object + 40,000-EAV-row performance benchmark
.venv/bin/python scripts/benchmark_20k.py --count 20000
```

---

## Non-Goals (Future Scope Only)

To keep the system simple, maintainable, and approachable for small institutions without IT staff, the following are intentionally **out of scope for v1**:

- Public-facing online collections website / visitor portal
- Full-text search inside attached PDF/Word file contents
- Multi-step accession/deaccession approval workflows
- Financial valuation, appraisal, or insurance modules
- Multi-institution / multi-tenant SaaS hosting
- Cloud sync or native mobile apps
- Controlled-vocabulary / AAT thesaurus management
- Custom report builders or third-party plugin loading

---

## Documentation Index

- **[docs/INSTALL_GUIDE.md](docs/INSTALL_GUIDE.md)** — Plain-language installation, firewall prompts, DHCP reservation, sleep settings, run-on-login/service setup, HTTPS tradeoff, Tailscale VPN, backup/restore steps, and troubleshooting
- **[docs/PACKAGING_PLAN.md](docs/PACKAGING_PLAN.md)** — Proposal for single-download executable packaging on Windows, macOS, and Linux
- **[docs/PROJECT_BRIEF.md](docs/PROJECT_BRIEF.md)** — Purpose, audience, constraints, architecture rationale, and glossary
- **[docs/DATA_MODEL.md](docs/DATA_MODEL.md)** — Full relational schema (PostgreSQL-portable) and Mermaid ER diagram
- **[docs/UI_SPEC.md](docs/UI_SPEC.md)** — Screen-by-screen UI behavioral specification
- **[docs/IMPORT_SPEC.md](docs/IMPORT_SPEC.md)** — Spreadsheet import wizard & validation specification
