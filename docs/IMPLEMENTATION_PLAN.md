# Implementation Plan

## Milestone Overview

| Phase | Name | Goal |
| :--- | :--- | :--- |
| **Phase 0** | Foundations | Docs, full schema, UI/import specs, rules, plan, open questions *(current)* |
| **Phase 1** | Skeleton & Auth | Project layout, config, SQLite WAL + Alembic, auth/roles, first-run wizard, 200-object seed script |
| **Phase 2** | Core Objects | Object CRUD, live metadata search, spreadsheet table with header sort/filter, object page, media/thumbs, locations, optimistic locking, audit log |
| **Phase 3** | Lists, Exhibitions, Loans & Recent | Unified module interface, saved views/lists, Exhibitions, Loans (incoming & outgoing), Recent |
| **Phase 4** | Import & Export | 5-step CSV/XLSX import wizard, saved mappings, validation + error CSV, dry run, transactional commit + undo, image folder linking, export |
| **Phase 5** | Backup, Restore & Settings | One-click archive backup, scheduled backups + retention, tested restore, admin settings (users, locations, custom fields, features, LAN/HTTPS/QR) |
| **Phase 6** | Hardening & Docs | Accessibility pass, 20,000-object benchmark, concurrency tests, README + plain-language install guide, executable packaging plan |

---

## Detailed Milestones & Acceptance Criteria

### Phase 1 — Skeleton, Database, Auth & First-Run Setup
- **Deliverables:**
  - `pyproject.toml` / pinned `requirements.txt` (FastAPI, Uvicorn, SQLAlchemy 2.x, Alembic, Jinja2, Pillow, openpyxl, argon2-cffi, itsdangerous/session middleware, qrcode, pytest, httpx).
  - Bundled static assets (`htmx.min.js`, local `IBM Plex Sans`, `Newsreader`, `IBM Plex Mono` font files, plain CSS matching mockups).
  - SQLite engine setup (`WAL`, `foreign_keys=ON`, `busy_timeout=5000`) + initial Alembic migration creating **all** tables from `docs/DATA_MODEL.md` (including `exhibitions` and `loans`).
  - Password hashing, login/logout, session cookies (`HttpOnly`, `SameSite=Lax`, `Secure` when HTTPS), login rate limiting, role checks (`user` vs `admin`).
  - First-run setup wizard (institution name, first admin user, module toggles, backup frequency & folder, network URL summary).
  - CLI seed script generating ~200 realistic sample objects across categories with generated placeholder images/thumbnails.
- **Acceptance Criteria:**
  - Fresh start opens First-Run Setup; completing it creates `admin` user and lands on `All Objects`.
  - Settings gear icon is visible to `admin` and hidden from `user`.
  - `pytest` passes for migrations, auth/permissions, rate limiting, and seed script.

### Phase 2 — Objects, Search, Media, Locations, Locking & Audit
- **Deliverables:**
  - `All Objects` screen with live search bar (`Search in` dropdown), left sidebar (`Saved views`), spreadsheet table with column-header sort/filter popovers, row checkboxes enabling `Add to list`.
  - Object Page (`Overview`, `Description`, `Condition`, `Location history`, `Documents`, `History`, `Print label`, `‹ Previous / Next ›`).
  - Image upload (disk storage + Pillow thumbnail generation, ordering, primary flag, captions) and document upload (PDF/Word/etc.).
  - Managed location hierarchy (`locations`) and atomic `Move…` action recording `location_history`.
  - Optimistic locking (`version` check on save) with conflict-review UI.
  - `audit_logs` recording creates/updates/deletes.
- **Acceptance Criteria:**
  - Searching matches across core fields and typed EAV custom fields with match-location hints.
  - Stale `version` submission is blocked with a clear conflict message (tested in `pytest` and browser).
  - No binary blobs exist in SQLite; media files and thumbnails exist on disk.

### Phase 3 — Lists, Exhibitions, Loans & Recent
- **Deliverables:**
  - Internal module registry interface (`ModuleRegistry`) controlling tab registration, sidebar lists, object-page sub-tabs, and search exclusion when disabled.
  - General Lists / Saved Views (`+ New view`, `Add to list` from All Objects & Object Page).
  - Exhibitions module: sidebar, `+ New exhibition` dialog (with "Start with" options), drag-to-reorder object checklist, case/mount/prep status, `Print checklist`.
  - Loans module: incoming & outgoing loans, status counts, due dates, loan documents, `Print loan agreement`.
  - `Recent` tab showing current user's recently viewed & edited objects.
- **Acceptance Criteria:**
  - Toggling `Exhibitions` or `Loans` off hides tabs, sidebar lists, object-page sub-tabs/chips, and excludes them from search—without deleting data.
  - Turning a module back on restores all data intact.

### Phase 4 — Import & Export Wizard
- **Deliverables:**
  - 5-step CSV/XLSX import wizard: upload/encoding/header preview → mapping + auto-suggest + saved mappings + inline custom field creation → validation + downloadable error CSV → dry run (`skip` / `update` / `create_new`) → single-transaction commit + Undo Import.
  - Multi-value delimiter splitting (`medium`, `keywords`) and optional server-side image folder linking.
  - CSV (UTF-8 BOM) and XLSX export for current view or full collection.
- **Acceptance Criteria:**
  - Duplicate accession numbers, bad dates, and over-long values are flagged with row-level error CSV.
  - Undo Import cleanly deletes newly created objects and restores updated objects to their prior state.

### Phase 5 — Backup, Restore & Admin Settings
- **Deliverables:**
  - One-button downloadable backup archive (ZIP containing consistent SQLite backup + `media/` directory + manifest).
  - Background scheduler for `daily` / `weekly` backups to configured folder with retention pruning.
  - Guided restore path (validates archive, restores DB + media, logs restore).
  - Admin Settings screens: `General` (including LAN toggle `127.0.0.1` ↔ `0.0.0.0`, LAN IP selector, copyable URL, QR code, optional self-signed HTTPS, allowed hosts), `Users & permissions`, `Fields & columns` (custom fields + locations), `Features` (turn-off confirmation with hidden counts & active/overdue loan warning + Advanced erase with auto-backup & typed confirmation).
  - Connection-drop ("server unreachable / reconnecting") banner preserving unsaved form inputs.
- **Acceptance Criteria:**
  - Backup → delete/modify data → Restore round-trip recovers exact DB and media state.
  - Turning off `Loans` with active/overdue loans requires explicit acknowledgment.

### Phase 6 — Hardening, Performance & Documentation
- **Deliverables:**
  - Accessibility audit (keyboard navigation, contrast, labels, ARIA/semantic landmarks).
  - Performance benchmark script & test with 20,000 objects (search, sort, filter latency).
  - Concurrency tests (simultaneous readers/writers in WAL mode + optimistic lock contention).
  - `README.md` and plain-language Install & Operations Guide (Windows/macOS/Linux firewall prompts, DHCP reservation/static IP, keeping host awake, run-on-login/service, Tailscale VPN for remote access, HTTPS warning tradeoff, troubleshooting).
  - Executable packaging proposal (`docs/PACKAGING_PLAN.md`) — plan only, no packaging implementation yet.
- **Acceptance Criteria:**
  - 20,000-object search and table render stay responsive; all automated tests and browser checks pass.

---

## Open Questions for User Approval

Before Phase 1 begins, please confirm or clarify the following:

1. **Top Navigation Tabs — Unified `Loans` (4 tabs) vs. Separate `Loans` + `Incoming` (5 tabs):**
   - `Collections_Database_Startup.md` specifies **4 fixed top tabs** (`All Objects, Exhibitions, Loans, Recent`) with a single unified `Loans` section distinguishing `incoming` vs. `outgoing` in the sidebar.
   - However, **Mockups 1–4** show **5 top tabs** (`All Objects, Exhibitions, Loans, Incoming, Recent`), where `Loans` shows outgoing loans and `Incoming` shows borrowed objects.
   - *Recommendation:* Keep the single `loans` database table with `direction` (`outgoing` | `incoming`), and follow the **4-tab** layout if you want a tighter tab bar, OR use the **5-tab** layout from the mockups if staff prefer separate `Loans` and `Incoming` tabs. Which do you prefer?

2. **Object Page Sub-Tabs & Actions:**
   - Mockup 2 includes `Overview | Description | Condition | Location history | Loans | Exhibitions | Documents`, plus `Print label`, `‹ Previous / Next ›`, and an inline `+ Add field` link.
   - `Startup.md` also asks for **change history** (audit log) on the object page. Adding an 8th sub-tab (`History`) — or showing recent changes at the bottom of `Overview` — keeps both specs satisfied. Do you prefer an explicit `History` sub-tab?

3. **Exhibition List Extra Columns (`Case / position`, `Mount`, `Prep status`):**
   - Mockup 3 shows per-object exhibition fields (`Case / position`, `Mount`, `Prep status`, `Notes`) and drag-to-reorder `#`. We included all of these in `exhibition_objects` in `docs/DATA_MODEL.md`. Confirm this matches your intent?

4. **Packaging / Runtime Assumptions:**
   - We plan to use Python 3.12+, `argon2-cffi` (for password hashing), `Pillow` (thumbnails), `openpyxl` (XLSX), `qrcode` (LAN setup QR), and `cryptography` (optional self-signed HTTPS cert generation) — all pure-Python or standard wheels, no external services. Any objections to this dependency set?
