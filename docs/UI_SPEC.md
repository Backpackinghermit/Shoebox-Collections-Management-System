# UI Specification

## 1. Design Principles & Visual Tokens

The UI is designed as a **calm, plain, high-contrast spreadsheet-like workspace**—not an enterprise suite or public CMS. The 6 HTML mockups in the repository root are the visual source of truth, paired with the behavioral rules below.

- **Palette:**
  - Page background: `#F3F5F2`
  - Card / table surface: `#FFFFFF`
  - Primary accent: `#2D6A4F` (hover `#215239`, focus/active tint `#E2EFE7`)
  - Text: primary `#1B2420`, secondary `#4A5750`, muted `#6B7280`
  - Borders: `#C9D1C8` (subtle), `#56635B` (inputs)
  - Status chips: Green `#2F7D4F` (On view / Done / Agreement signed), Blue `#2E5FA8` (In storage), Amber `#B26A00` (Needs conservation / Awaiting signature), Red `#B3392B` (Overdue / Danger), Neutral `#6B7280`
- **Typography:** `IBM Plex Sans` (14px body, 16px inputs) with `Newsreader` for titles/tabs and `IBM Plex Mono` for accession/loan numbers. All font files are bundled locally (no external CDN calls at runtime), with system font fallbacks.
- **Accessibility & Targets:**
  - `3px solid #2D6A4F` (`outline-offset: 2px`) focus ring on all interactive controls.
  - Minimum `44×44px` click targets for icon buttons; `48px` search bar height.
  - Semantic HTML (`<nav>`, `<main>`, `<aside>`, `<table>`, `<dialog>`), explicit `<label>` elements, keyboard-navigable tables.
  - Desktop-first layout, responsive down to tablet widths.
- **Connection Loss Protection:**
  - If HTMX/fetch requests fail due to server disconnect, display a persistent top banner: *"Server unreachable — reconnecting… Unsaved changes are preserved on this page."* Never discard unsaved form inputs silently.

---

## 2. Global Layout

- **Top Header Bar:**
  - Left: Institution name (`[Your Institution]`) + `"Collections"` subtitle.
  - Center: Global Search Bar (`48px` height) with an integrated `"Search in: All fields ▾"` dropdown (All fields / Title / Accession # / Maker / Materials / Description / Custom fields). No toggle chips.
  - Right:
    - **Settings Gear Icon (`⚙`)**: Visible **only** to `admin` users. Opens Settings (`/settings`).
    - **User Avatar / Menu**: Visible to all logged-in users (Profile, Change Password, Log Out).
- **Fixed Top Tab Bar (no scrolling tab bar):**
  - Core tabs: **All Objects**, **Recent**.
  - Optional module tabs (shown only when enabled in `Settings → Features`):
    - **Exhibitions**
    - **Loans** *(Consolidated single tab covering both `Outgoing` and `Incoming` loans, grouped/filterable in the sidebar.)*
- **Footer Status Bar:**
  - Left: Match/selection summary (e.g., `6 of 1,248 objects match "indigo"`), hint (`Click a row to open it`).
  - Right: `Last backup: <timestamp>`.

---

## 3. Screen-by-Screen Specification

### 3.1 All Objects (Main Screen — Default Landing)
- **Left Sidebar:**
  - `+ New view` button.
  - `Saved views` list with live counts: `All objects`, `On view`, `In storage`, `Needs conservation`, plus user-created lists/views.
- **Main Area:**
  - Action bar above table: selection count (`0 selected`), `Add to list ▾` button (disabled until ≥ 1 row checkbox is selected), `+ Add object` button.
  - Spreadsheet-like table:
    - Checkbox column for multi-row selection.
    - Columns: `Accession #`, `Title` (with match-location hint when searching, e.g., *Matched in materials*), `Maker / Culture`, `Date`, `Materials`, `Location`, `Status`, plus any custom fields marked `show_in_table`.
    - Sort (`↑` / `↓`) and column-level filter popovers (`▾`) live directly inside column headers—no separate filter toolbar.
    - Live filtering as the user types in the search bar (HTMX debounced swap of table body + footer count).
    - Clicking a row (outside the checkbox) opens the Object Page.

### 3.2 Object Page
- **Breadcrumb & Actions Bar:**
  - `All Objects / <Accession #>`, `‹ Previous` / `Next ›` object navigation, `Print label`, `Add to list ▾`, `Edit` (or `Save` / `Cancel` in edit mode).
- **Left Column (Media & Lists):**
  - Primary image viewer + thumbnail strip (reorderable, set primary, caption, `+ Add image`).
  - `In these lists` chip list + `Add to list +` control (excludes hidden modules).
- **Right Column (Record Details):**
  - Header: Title, Status chip, Condition chip.
  - Sub-tabs: `Overview`, `Condition`, `Location history`, `Loans` *(hidden if Loans off)*, `Exhibitions` *(hidden if Exhibitions off)*, `Documents`, `History` (audit log).
  - Overview fields: Accession #, Object name/type, Maker/culture, Date, Description (100–200 word summary paragraph), Materials (multi-value chips), Dimensions, Current location (with inline `Move…` modal trigger), Credit line, Keywords (chips), Custom fields (with `+ Add field` shortcut for admins), Notes.
  - **Optimistic Locking Conflict Banner:** If `version` mismatches on save, block the overwrite and show a clear banner: *"This record was updated by [user] at [time] while you were editing. Review their changes before saving."*

### 3.3 Exhibitions Tab *(Optional Module)*
- **Left Sidebar:** `+ New exhibition` button; list of exhibitions with object counts (`Fall Exhibition 2027 (24)`, `Spring Textile Display (0)`, `Permanent Gallery 2 (58)`), and collapsible `Past exhibitions`.
- **Main Area:**
  - Exhibition header: Name, Venue/Gallery, Opens/Closes dates, Curator, `Details` edit button, `Print checklist` button, `+ Add objects` button.
  - Object table: `#` (drag-to-reorder), `Accession #`, `Title`, `Case / position`, `Mount`, `Prep status` (`Done`, `Scheduled`, `Not started`), `Notes`.
- **New Exhibition Dialog:**
  - Fields: `Name`, `Opens`, `Closes`, `Venue`, `Notes`.
  - `Start with` radio options: *An empty list*, *The N objects selected in All Objects*, or *The N current search results*.

### 3.4 Loans Tab *(Optional Module)*
- **Left Sidebar:** `+ New loan` button; grouped/filterable by direction (`Outgoing loans` / `Incoming loans`) and status buckets with counts (`Active loans`, `Pending agreements`, `Overdue`, `Returned`).
- **Main Area:**
  - Header: Loan group title, `Print loan agreement`, `+ Add loan`.
  - Table: `Loan #`, `Direction` (if unified), `Objects`, `Borrower / Lender`, `Out / Start`, `Due back`, `Status` (`Agreement signed`, `Awaiting signature`, `Overdue`, `Returned`), `Next step`.
  - Clicking a loan opens its detail view with full contact details, notes, object list, and attached loan documents.

### 3.5 Recent Tab
- Two clean lists for the current user: **Recently Viewed** and **Recently Edited** objects, showing Accession #, Title, Status, and timestamp.

### 3.6 First-Run Setup Wizard
- Shown automatically on first launch when `setup_completed` is false.
- Step 1: Institution name + First administrator account (username, display name, password).
- Step 2: Optional features (`Exhibitions` checked by default, `Loans` unchecked by default) with plain-language explanations.
- Step 3: Backup frequency (`Every day`, `Every week`, `Manual only`) + backup folder path.
- Final screen: Confirmation + Network URLs (localhost and LAN IP/QR if LAN sharing is enabled).

### 3.7 Settings Area *(Admin Only)*
- Left sidebar (`‹ Back to collection`):
  - `General`: Institution name, Network access ("Allow other computers on this network" toggle, LAN IP selector, copyable URL, QR code, optional HTTPS toggle, allowed hosts).
  - `Users & permissions`: Create/deactivate users, reset passwords, set role (`user` / `admin`).
  - `Fields & columns`: Manage custom fields (`text`, `number`, `date`, `choice`) and managed location hierarchy.
  - `Features`: Toggle `Exhibitions` and `Loans`. Turning off a module with data opens a confirmation modal showing exact hidden counts (e.g., *"3 exhibitions, 41 objects will be hidden, not deleted"*), plus a stronger acknowledgment checkbox if active or overdue loans exist. Includes an `Advanced` section for `"Erase all <module> data"` (auto-backup + typed confirmation).
  - `Import & export`: Launch CSV/XLSX Import Wizard, view past import jobs (with Undo), or download full CSV/XLSX export.
  - `Backup & restore`: One-button downloadable archive backup, backup frequency & retention settings, and guided restore upload/verification.

---

## 4. Component Inventory

| Component | Purpose | Location |
| :--- | :--- | :--- |
| `app_shell.html` | Top bar, global search, tabs, connection banner, footer | Base template |
| `object_table.html` | Reusable spreadsheet table with header sort/filter & checkboxes | All Objects, Saved Views |
| `header_filter_popover.html` | Column sort + distinct-value/range filter dropdown | Table headers |
| `object_detail.html` | Object header, sub-tabs, inline/edit form, conflict banner | Object Page |
| `move_location_modal.html` | Quick move dialog recording `from`, `to`, `reason` | Object Page |
| `add_to_list_modal.html` | Assign selected objects to list / exhibition / loan | All Objects, Object Page |
| `new_list_dialog.html` | Create list/exhibition/loan with "Start with" options | Exhibitions, Loans, Views |
| `feature_toggle_modal.html` | Turn-off confirmation with counts & overdue warning | Settings → Features |
| `import_wizard_*.html` | Multi-step upload → map → validate → dry-run → commit | Settings → Import & Export |
