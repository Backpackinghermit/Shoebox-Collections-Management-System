# Project Brief: Collections Database for Small Institutions

## 1. Purpose & Vision

Many small cultural institutions — local museums, archives, historical societies, and community collections — manage their holdings in spreadsheets. Spreadsheets become fragile as collections grow: accession numbers collide, vocabulary drifts (`"Wood"`, `"wood"`, `"Wood, oak"`), location history is lost, and images live in disconnected folders.

Commercial or enterprise collections management systems (e.g., CollectionSpace, CollectiveAccess, PastPerfect, or SaaS platforms) are either too expensive, require specialist IT staff to install and maintain, or overwhelm volunteers and part-time staff with complex workflows. Web publishing platforms like Omeka focus on public exhibits rather than core collections management.

This project is a **deliberate "next step up from a spreadsheet"**:
- A real, relational SQL-backed collections database.
- A calm, plain, spreadsheet-familiar web UI.
- Zero-admin local installation with no cloud accounts, no subscriptions, and no external runtime dependencies.

## 2. Target Users & Environment

- **Primary users:** Registrars, curators, volunteers, and conservators at small cultural institutions with no dedicated IT staff.
- **Scale:** 1,000 to 200,000+ objects; 1–10 concurrent users on a local area network (LAN).
- **Roles:**
  - **Regular User (`user`):** Browse, search, add/edit objects, manage locations, attach media, create/manage lists, exhibitions, and loans (when enabled).
  - **Administrator / Editor (`admin`):** All regular user capabilities plus access to Settings (general settings, user management, custom fields, location hierarchy, feature toggles, import/export, network access, and backup/restore).
- **Platforms:** Linux, Windows, and macOS (developed on Linux; cross-platform Python).

## 3. Core Design Constraints

1. **Simplicity over feature breadth:** When in doubt, cut the feature and keep the UI plain. Do not build a general-purpose CMS or public publishing site.
2. **Offline-first & local-only:** All data, images, documents, and fonts/assets live locally. Zero telemetry and zero external network calls at runtime.
3. **No silent overwrites:** Concurrent editing on the same record is protected by optimistic locking (`version` counter).
4. **No lock-in:** Full CSV/XLSX export and one-click downloadable backups (database + media files).
5. **Module toggles control visibility, never data:** Optional modules (`Exhibitions`, `Loans`) are always present in the database schema. Turning a module off hides its UI and excludes it from search, while preserving all data in the database and backups.

## 4. Architecture Decisions & Rationale

| Decision | Choice | Rationale |
| :--- | :--- | :--- |
| **Runtime & Backend** | **Python 3.12+ & FastAPI** | Fast to iterate, strong typing, mature ecosystem, and straightforward to package later as a single executable (e.g., PyInstaller) without requiring Node.js or Docker. |
| **Database** | **SQLite (WAL mode + `PRAGMA foreign_keys=ON`) via SQLAlchemy 2.x** | Zero-admin single-file database. WAL mode supports concurrent reads alongside writes for 1–10 LAN users. Using SQLAlchemy 2.x ORM + Alembic migrations keeps the schema versioned and portable to PostgreSQL later without a rewrite. |
| **Frontend UI** | **Jinja2 templates + HTMX + plain CSS** | Server-rendered HTML with HTMX gives live search, inline filtering, and modal dialogs without a SPA build step, npm dependency tree, or duplicated client/server state. |
| **Media Storage** | **Files on disk in managed data directory** | Images, generated thumbnails, and documents are stored on disk (`data/media/images/`, `data/media/thumbs/`, `data/media/docs/`). Only relative paths, SHA-256 hashes, MIME types, sizes, and dimensions are stored in SQLite—never binary blobs. |
| **Custom Fields** | **Typed EAV (`custom_field_definitions` + `custom_field_values`)** | Separate indexed columns (`value_text`, `value_number`, `value_date`) allow fast live sorting, filtering, and search across custom fields while remaining 100% portable between SQLite and PostgreSQL. |
| **Authentication** | **Session cookies (Argon2/bcrypt password hashes)** | `HttpOnly`, `SameSite=Lax`, `Secure` when HTTPS is enabled. Login rate limiting protects against brute-force attempts on LAN/VPN. |
| **Internal Module Interface** | **Unified module registry (`Exhibitions`, `Loans`)** | Modules register their top tabs, sidebar lists, and object-page sub-tabs behind one internal Python interface without third-party plugin loading. |
| **Networking** | **Default `127.0.0.1`, optional `0.0.0.0` LAN bind + optional self-signed HTTPS** | Safe by default. Admins can enable LAN sharing in Settings, view/copy LAN URLs and QR codes, and optionally enable HTTPS. Remote access is documented via VPN (e.g., Tailscale), never public port forwarding. |

## 5. Non-Goals (Future Scope Only)

The following are explicitly **out of scope for v1** and must not be built now (noted only as potential future directions):
- Public-facing website or online collections portal.
- Full-text search inside attached PDF/Word document contents.
- Formal accessioning/deaccessioning approval workflows.
- Financial valuation, insurance, or appraisal modules.
- Multi-institution / multi-tenant hosting.
- Cloud sync or mobile native apps.
- Full controlled-vocabulary / AAT thesaurus management.
- Advanced custom report builders.
- Third-party plugin marketplace or external plugin loading.

## 6. Glossary

- **Accession / Object Number:** The unique, user-facing identifier assigned to an object by the institution (e.g., `1987.014.003`).
- **Collection Folder (Data Directory):** The single portable directory containing the SQLite database (`collections.db`), media files (`media/`), automatic backups (`backups/`), and local configuration.
- **Custom Field:** An admin-defined metadata field (`text`, `number`, `date`, or `choice`) stored in the typed EAV tables.
- **List ("Space"):** A named collection of objects. Lists have a `list_type` (`general` / saved view, `exhibition`, or `loan`).
- **Module:** An optional feature area (`exhibitions`, `loans`) that can be toggled on or off by an administrator without altering the database schema or deleting data.
- **Optimistic Locking:** Concurrency control using a `version` integer on editable records so a stale form submission cannot silently overwrite another user's newer edit.
- **WAL Mode:** SQLite Write-Ahead Logging mode, allowing concurrent readers while a write transaction is in progress.
