# Import & Export Specification

## 1. Overview

Spreadsheet import is a first-class adoption feature. Institutions migrating from Excel or CSV files must be able to bring in their data cleanly, catch errors before committing, and undo an import if something looks wrong. Export to CSV/XLSX ensures institutions are never locked in.

Both Import and Export live under **Settings → Import & export** (admin only).

---

## 2. Import Wizard Flow (5 Steps)

### Step 1: Upload & Preview
- **Supported formats:** `.csv`, `.tsv`, `.xlsx` (`.xls` rejected with a clear prompt to save as `.xlsx` or `.csv`).
- **Encoding & dialect detection (CSV):** Auto-detect UTF-8 (with or without BOM), UTF-16, and Windows-1252/Latin-1 using `charset-normalizer` (or `chardet`) + Python `csv.Sniffer` for delimiter (`,`, `;`, `\t`). Allow manual override if detection looks wrong.
- **Header row detection:** Auto-detect the first non-empty row as the header row, with a numeric selector (`Header row: [1]`) in case title banners occupy rows 1–2.
- **Preview:** Display the first 10 parsed rows in a scrollable table.

### Step 2: Column-to-Field Mapping
- **Auto-suggestion:** Match spreadsheet headers to core object fields and existing custom fields using case-insensitive normalization + fuzzy string similarity (e.g., `"Acc. No."` → `accession_number`, `"Object Name"` → `object_type`, `"Materials"` → `medium`, `"Current Location"` → `current_location`).
- **Mapping targets per column:**
  - Any core `objects` field (`accession_number`, `title`, `object_type`, `description`, `maker`, `date_display`, `medium`, `dimensions`, `condition`, `condition_notes`, `provenance`, `credit_line`, `keywords`, `notes`, `status`, `current_location`).
  - Any existing `custom_field_definitions` field.
  - **Create new custom field on the spot** (inline mini-form: label + type `text`/`number`/`date`/`choice`).
  - **Image filename column** (optional): links matching filenames from a user-specified local folder on the server.
  - **Ignore column**.
- **Saved Mappings:** Users can save the current column mapping under a name (stored in `import_mappings`) and reload it on future imports.
- **Multi-value & Image Options:**
  - Specify delimiter for multi-value fields such as `medium` or `keywords` (default `;` or `,`).
  - Optional server-side folder path for image filename matching (e.g., `/path/to/photos/`).

### Step 3: Validation
Run full validation across all rows before any database write:
- **Required fields:** `accession_number` and `title` must be non-empty (unless `mode == 'update'` where `accession_number` is required).
- **Duplicate accession numbers:**
  - Duplicate within the uploaded file itself (always flagged as an error).
  - Duplicate against existing `objects.accession_number` in the database (flagged as conflict; handled per Step 4 mode).
- **Data type & length checks:**
  - `number` custom fields must parse as valid decimals.
  - `date` custom fields must parse cleanly (ISO `YYYY-MM-DD`, `MM/DD/YYYY`, `YYYY-MM`, or `YYYY`).
  - `choice` custom fields must match an existing choice (or offer to add new choices during mapping).
  - String lengths must not exceed column limits (`accession_number` ≤ 100, `title` ≤ 255, etc.).
- **Location matching:** Match location strings against `locations.full_path` or `locations.name`; flag unknown locations with an option to auto-create them on commit.
- **Image filename checks (if image folder provided):** Warn (non-fatal) if a referenced filename is missing from the folder.
- **Error Report:** Display per-row errors/warnings in the UI and provide a **Download Error Report (CSV)** button containing `row_number`, `accession_number`, `column`, `severity`, and `message`. Rows with fatal errors cannot be committed until fixed or skipped.

### Step 4: Dry Run & Conflict Strategy
- **Existing-record handling mode:**
  - `skip`: **Skip existing** records matching `accession_number`; only create new objects.
  - `update`: **Update existing** records matching `accession_number` (mapped non-empty columns overwrite existing values; `version` increments; previous state is snapshotted in `import_job_rows` for undo).
  - `create_new`: **Import as new** (fails validation if `accession_number` already exists in DB).
- **Dry-run summary:** Show exact counts before committing:
  - `X` objects to create
  - `Y` objects to update
  - `Z` rows to skip
  - `W` warnings (e.g., missing image files, new locations to auto-create)

### Step 5: Single-Transaction Commit & Undo
- **Atomic commit:** Execute all creates, updates, custom field values, location assignments/history, image copies + thumbnail generation, and audit log entries inside a **single database transaction**. If any unexpected error occurs, roll back the entire import.
- **Import Log & Undo:**
  - Record an `import_jobs` row + `import_job_rows` (`created` or `updated` with `previous_state_json`).
  - On the Import History screen, show an **Undo Import** button for committed jobs:
    - Deletes objects created by that job (only if not subsequently referenced by new loans/exhibitions, or warns clearly).
    - Restores updated objects to their `previous_state_json`.
    - Marks the job `undone` and writes an `audit_logs` entry.

---

## 3. Export Specification

- **Formats:** CSV (UTF-8 with BOM for Excel compatibility) and XLSX.
- **Scopes:**
  - **Current view / search results** (from All Objects or a Saved View).
  - **Full collection export** (from Settings → Import & export): exports all objects, all core columns, all custom fields as columns, current location path, and list memberships.
- **Module rule:** Full exports include all core object data; module-specific exports (e.g., exhibition checklists) are available from their own tabs when enabled.
