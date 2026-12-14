# Data Model Specification

## 1. Portability & Database Rules

- **Engine:** SQLite 3 with `PRAGMA journal_mode=WAL;`, `PRAGMA foreign_keys=ON;`, and `PRAGMA busy_timeout=5000;` enabled on every connection.
- **ORM & Migrations:** SQLAlchemy 2.x declarative models + Alembic migrations.
- **PostgreSQL Portability:** Use standard SQL types (`Integer`, `String(N)`, `Text`, `Numeric(18, 6)`, `Date`, `DateTime(timezone=True)`, `Boolean`) and explicit foreign keys/indexes. Avoid SQLite-specific DDL or JSON query operators.
- **No Binary Blobs:** Images and documents live on disk in the managed data directory; only relative paths and metadata are stored in the database.
- **All Module Tables Always Exist:** `exhibitions`, `exhibition_objects`, `loans`, and `loan_objects` are created during initial migration regardless of whether the Exhibitions or Loans module is enabled.

---

## 2. Entity-Relationship Diagram

```mermaid
erDiagram
    users ||--o{ objects : "creates / updates"
    users ||--o{ location_history : "moves"
    users ||--o{ audit_logs : "performs"
    users ||--o{ recent_object_views : "views"
    users ||--o{ lists : "creates"
    users ||--o{ import_jobs : "runs"

    locations ||--o{ locations : "parent"
    locations ||--o{ objects : "current_location"
    locations ||--o{ location_history : "from / to"

    objects ||--o{ object_images : "has images"
    objects ||--o{ object_documents : "has docs"
    objects ||--o{ location_history : "has moves"
    objects ||--o{ custom_field_values : "has values"
    objects ||--o{ list_items : "in lists"
    objects ||--o{ exhibition_objects : "in exhibitions"
    objects ||--o{ loan_objects : "in loans"
    objects ||--o{ recent_object_views : "recently viewed"

    custom_field_definitions ||--o{ custom_field_values : "defines"

    lists ||--o{ list_items : "contains"
    exhibitions ||--o{ exhibition_objects : "includes"
    loans ||--o{ loan_objects : "includes"
    loans ||--o{ loan_documents : "attaches"

    import_jobs ||--o{ import_job_rows : "logs"
```

---

## 3. Table Definitions

### 3.1 `app_settings` & `feature_flags`
Stores institution-level configuration and module toggle state.

- **`app_settings`**
  - `key` (`String(100)`, PK) — e.g. `institution_name`, `setup_completed`, `bind_host`, `port`, `lan_enabled`, `preferred_lan_ip`, `https_enabled`, `allowed_hosts`, `backup_frequency` (`manual` | `daily` | `weekly`), `backup_dir`, `backup_retention_count`, `last_backup_at`
  - `value` (`Text`, nullable)
  - `updated_at` (`DateTime(timezone=True)`, not null)
  - `updated_by` (`Integer`, FK → `users.id`, nullable)

- **`feature_flags`**
  - `module_key` (`String(50)`, PK) — `'exhibitions'`, `'loans'`
  - `enabled` (`Boolean`, not null, default `False`)
  - `updated_at` (`DateTime(timezone=True)`, not null)
  - `updated_by` (`Integer`, FK → `users.id`, nullable)

### 3.2 `users` & `user_sessions`
- **`users`**
  - `id` (`Integer`, PK, autoincrement)
  - `username` (`String(80)`, unique, not null, indexed)
  - `display_name` (`String(120)`, not null)
  - `email` (`String(255)`, nullable)
  - `password_hash` (`String(255)`, not null) — Argon2id / bcrypt
  - `role` (`String(20)`, not null, default `'user'`) — `'user'` | `'admin'`
  - `is_active` (`Boolean`, not null, default `True`)
  - `created_at` (`DateTime(timezone=True)`, not null)
  - `updated_at` (`DateTime(timezone=True)`, not null)

- **`user_sessions`**
  - `id` (`String(64)`, PK) — cryptographically random token hash
  - `user_id` (`Integer`, FK → `users.id` ON DELETE CASCADE, not null, indexed)
  - `created_at` (`DateTime(timezone=True)`, not null)
  - `expires_at` (`DateTime(timezone=True)`, not null, indexed)
  - `ip_address` (`String(45)`, nullable)
  - `user_agent` (`String(255)`, nullable)

### 3.3 `locations` & `location_history`
- **`locations`**
  - `id` (`Integer`, PK, autoincrement)
  - `name` (`String(120)`, not null) — e.g., `"Storage B-12"` or `"Shelf 3"`
  - `full_path` (`String(500)`, not null, unique, indexed) — e.g., `"Main Building > Basement > Storage B-12"`
  - `parent_id` (`Integer`, FK → `locations.id` ON DELETE RESTRICT, nullable, indexed)
  - `notes` (`Text`, nullable)
  - `is_active` (`Boolean`, not null, default `True`)
  - `created_at` (`DateTime(timezone=True)`, not null)

- **`location_history`**
  - `id` (`Integer`, PK, autoincrement)
  - `object_id` (`Integer`, FK → `objects.id` ON DELETE CASCADE, not null, indexed)
  - `from_location_id` (`Integer`, FK → `locations.id` ON DELETE SET NULL, nullable)
  - `to_location_id` (`Integer`, FK → `locations.id` ON DELETE SET NULL, nullable)
  - `from_location_text` (`String(500)`, nullable) — snapshot in case location is later renamed/archived
  - `to_location_text` (`String(500)`, not null)
  - `moved_by` (`Integer`, FK → `users.id` ON DELETE SET NULL, nullable)
  - `moved_at` (`DateTime(timezone=True)`, not null, indexed)
  - `reason` (`String(255)`, nullable)

### 3.4 `objects`
Core catalog record.
- `id` (`Integer`, PK, autoincrement)
- `accession_number` (`String(100)`, unique, not null, indexed)
- `accession_date` (`Date`, nullable, indexed) — date the object was accessioned into the collection
- `title` (`String(255)`, not null, indexed)
- `object_type` (`String(120)`, nullable, indexed) — e.g., `"Quilt"`, `"Ceramic"`, `"Document"`
- `description` (`Text`, nullable)
- `maker` (`String(255)`, nullable, indexed) — maker / creator / culture
- `date_display` (`String(120)`, nullable) — e.g., `"ca. 1890"`, `"1845"`
- `date_start` (`Integer`, nullable, indexed) — normalized year for range sorting/filtering
- `date_end` (`Integer`, nullable)
- `medium` (`String(500)`, nullable) — medium / materials (supports delimiter-separated multi-value display)
- `dimensions` (`String(255)`, nullable)
- `condition` (`String(120)`, nullable) — e.g., `"Good"`, `"Fair"`, `"Needs conservation"`
- `condition_notes` (`Text`, nullable)
- `provenance` (`Text`, nullable)
- `credit_line` (`String(255)`, nullable)
- `keywords` (`String(500)`, nullable) — comma-separated tags/keywords
- `notes` (`Text`, nullable)
- `status` (`String(60)`, not null, default `'In storage'`, indexed) — `'In storage'` | `'On view'` | `'Needs conservation'` | `'On loan'` | `'Deaccessioned'` (or custom text)
- `current_location_id` (`Integer`, FK → `locations.id` ON DELETE SET NULL, nullable, indexed)
- `version` (`Integer`, not null, default `1`) — optimistic locking counter
- `created_at` (`DateTime(timezone=True)`, not null)
- `created_by` (`Integer`, FK → `users.id` ON DELETE SET NULL, nullable)
- `updated_at` (`DateTime(timezone=True)`, not null, indexed)
- `updated_by` (`Integer`, FK → `users.id` ON DELETE SET NULL, nullable)

### 3.5 `custom_field_definitions` & `custom_field_values` (Typed EAV)
- **`custom_field_definitions`**
  - `id` (`Integer`, PK, autoincrement)
  - `field_key` (`String(80)`, unique, not null) — slug identifier
  - `label` (`String(120)`, not null)
  - `field_type` (`String(20)`, not null) — `'text'` | `'number'` | `'date'` | `'choice'`
  - `choices_json` (`Text`, nullable) — JSON array of allowed options when `field_type='choice'`
  - `show_in_table` (`Boolean`, not null, default `False`)
  - `sort_order` (`Integer`, not null, default `0`)
  - `created_at` (`DateTime(timezone=True)`, not null)

- **`custom_field_values`**
  - `id` (`Integer`, PK, autoincrement)
  - `object_id` (`Integer`, FK → `objects.id` ON DELETE CASCADE, not null)
  - `field_id` (`Integer`, FK → `custom_field_definitions.id` ON DELETE CASCADE, not null)
  - `value_text` (`String(1000)`, nullable, indexed) — used for `'text'` and `'choice'`
  - `value_number` (`Numeric(18, 6)`, nullable, indexed) — used for `'number'`
  - `value_date` (`Date`, nullable, indexed) — used for `'date'`
  - **Constraints:** `UNIQUE (object_id, field_id)`
  - **Indexes:** `(field_id, value_text)`, `(field_id, value_number)`, `(field_id, value_date)`

### 3.6 `object_images` & `object_documents`
- **`object_images`**
  - `id` (`Integer`, PK, autoincrement)
  - `object_id` (`Integer`, FK → `objects.id` ON DELETE CASCADE, not null, indexed)
  - `file_path` (`String(500)`, not null) — relative to `data/media/`
  - `thumb_path` (`String(500)`, not null) — relative to `data/media/`
  - `original_filename` (`String(255)`, not null)
  - `mime_type` (`String(100)`, not null)
  - `file_size` (`Integer`, not null)
  - `sha256` (`String(64)`, not null, indexed)
  - `width` (`Integer`, nullable)
  - `height` (`Integer`, nullable)
  - `caption` (`String(500)`, nullable)
  - `sort_order` (`Integer`, not null, default `0`)
  - `is_primary` (`Boolean`, not null, default `False`)
  - `uploaded_at` (`DateTime(timezone=True)`, not null)
  - `uploaded_by` (`Integer`, FK → `users.id` ON DELETE SET NULL, nullable)

- **`object_documents`**
  - `id` (`Integer`, PK, autoincrement)
  - `object_id` (`Integer`, FK → `objects.id` ON DELETE CASCADE, not null, indexed)
  - `file_path` (`String(500)`, not null)
  - `original_filename` (`String(255)`, not null)
  - `title` (`String(255)`, not null)
  - `doc_type` (`String(60)`, nullable) — e.g., `'Condition report'`, `'Deed of gift'`, `'Correspondence'`, `'Other'`
  - `mime_type` (`String(100)`, not null)
  - `file_size` (`Integer`, not null)
  - `sha256` (`String(64)`, not null, indexed)
  - `uploaded_at` (`DateTime(timezone=True)`, not null)
  - `uploaded_by` (`Integer`, FK → `users.id` ON DELETE SET NULL, nullable)

### 3.7 `lists` & `list_items` (General Lists / Saved Views)
- **`lists`**
  - `id` (`Integer`, PK, autoincrement)
  - `name` (`String(160)`, not null)
  - `list_type` (`String(30)`, not null, default `'general'`, indexed) — `'general'` | `'saved_view'`
  - `filter_json` (`Text`, nullable) — optional saved filter/sort criteria for `'saved_view'`
  - `description` (`Text`, nullable)
  - `created_by` (`Integer`, FK → `users.id` ON DELETE SET NULL, nullable)
  - `created_at` (`DateTime(timezone=True)`, not null)
  - `updated_at` (`DateTime(timezone=True)`, not null)

- **`list_items`**
  - `id` (`Integer`, PK, autoincrement)
  - `list_id` (`Integer`, FK → `lists.id` ON DELETE CASCADE, not null, indexed)
  - `object_id` (`Integer`, FK → `objects.id` ON DELETE CASCADE, not null, indexed)
  - `sort_order` (`Integer`, not null, default `0`)
  - `notes` (`Text`, nullable)
  - `added_at` (`DateTime(timezone=True)`, not null)
  - **Constraints:** `UNIQUE (list_id, object_id)`

### 3.8 `exhibitions` & `exhibition_objects` (Optional Module: `exhibitions`)
- **`exhibitions`**
  - `id` (`Integer`, PK, autoincrement)
  - `name` (`String(200)`, not null)
  - `venue` (`String(200)`, nullable)
  - `curator` (`String(160)`, nullable)
  - `opens_on` (`Date`, nullable)
  - `closes_on` (`Date`, nullable)
  - `status` (`String(40)`, not null, default `'planned'`) — `'planned'` | `'current'` | `'past'`
  - `notes` (`Text`, nullable)
  - `version` (`Integer`, not null, default `1`)
  - `created_by` (`Integer`, FK → `users.id` ON DELETE SET NULL, nullable)
  - `created_at` (`DateTime(timezone=True)`, not null)
  - `updated_at` (`DateTime(timezone=True)`, not null)

- **`exhibition_objects`**
  - `id` (`Integer`, PK, autoincrement)
  - `exhibition_id` (`Integer`, FK → `exhibitions.id` ON DELETE CASCADE, not null, indexed)
  - `object_id` (`Integer`, FK → `objects.id` ON DELETE CASCADE, not null, indexed)
  - `sort_order` (`Integer`, not null, default `0`)
  - `case_position` (`String(120)`, nullable)
  - `mount_type` (`String(120)`, nullable)
  - `prep_status` (`String(40)`, not null, default `'not_started'`) — `'not_started'` | `'scheduled'` | `'done'`
  - `notes` (`Text`, nullable)
  - **Constraints:** `UNIQUE (exhibition_id, object_id)`

### 3.9 `loans`, `loan_objects`, & `loan_documents` (Optional Module: `loans`)
- **`loans`**
  - `id` (`Integer`, PK, autoincrement)
  - `loan_number` (`String(80)`, unique, not null, indexed) — e.g., `L-2027-004`
  - `direction` (`String(20)`, not null, indexed) — `'outgoing'` | `'incoming'`
  - `counterparty_name` (`String(200)`, not null) — borrower or lender organization/person
  - `contact_details` (`Text`, nullable)
  - `start_date` (`Date`, nullable)
  - `end_date` (`Date`, nullable, indexed)
  - `status` (`String(40)`, not null, default `'requested'`, indexed) — `'requested'` | `'approved'` | `'active'` | `'overdue'` | `'returned'`
  - `next_step` (`String(255)`, nullable)
  - `notes` (`Text`, nullable)
  - `version` (`Integer`, not null, default `1`)
  - `created_by` (`Integer`, FK → `users.id` ON DELETE SET NULL, nullable)
  - `created_at` (`DateTime(timezone=True)`, not null)
  - `updated_at` (`DateTime(timezone=True)`, not null)

- **`loan_objects`**
  - `id` (`Integer`, PK, autoincrement)
  - `loan_id` (`Integer`, FK → `loans.id` ON DELETE CASCADE, not null, indexed)
  - `object_id` (`Integer`, FK → `objects.id` ON DELETE CASCADE, not null, indexed)
  - `notes` (`Text`, nullable)
  - **Constraints:** `UNIQUE (loan_id, object_id)`

- **`loan_documents`**
  - `id` (`Integer`, PK, autoincrement)
  - `loan_id` (`Integer`, FK → `loans.id` ON DELETE CASCADE, not null, indexed)
  - `file_path` (`String(500)`, not null)
  - `original_filename` (`String(255)`, not null)
  - `title` (`String(255)`, not null)
  - `mime_type` (`String(100)`, not null)
  - `file_size` (`Integer`, not null)
  - `sha256` (`String(64)`, not null)
  - `uploaded_at` (`DateTime(timezone=True)`, not null)

### 3.10 `recent_object_views`, `audit_logs`, `import_jobs`, `import_mappings`
- **`recent_object_views`**
  - `id` (`Integer`, PK, autoincrement)
  - `user_id` (`Integer`, FK → `users.id` ON DELETE CASCADE, not null)
  - `object_id` (`Integer`, FK → `objects.id` ON DELETE CASCADE, not null)
  - `action` (`String(20)`, not null) — `'viewed'` | `'edited'`
  - `occurred_at` (`DateTime(timezone=True)`, not null, indexed)
  - **Indexes:** `(user_id, occurred_at)`

- **`audit_logs`**
  - `id` (`Integer`, PK, autoincrement)
  - `user_id` (`Integer`, FK → `users.id` ON DELETE SET NULL, nullable, indexed)
  - `username_snapshot` (`String(80)`, not null)
  - `entity_type` (`String(50)`, not null, indexed) — `'object'`, `'list'`, `'exhibition'`, `'loan'`, `'settings'`, `'feature_flag'`, `'user'`, `'import'`
  - `entity_id` (`String(80)`, nullable, indexed)
  - `action` (`String(40)`, not null) — `'create'`, `'update'`, `'delete'`, `'toggle'`, `'import'`, `'undo_import'`, `'restore'`
  - `summary` (`String(500)`, not null)
  - `changes_json` (`Text`, nullable) — JSON diff of changed fields
  - `created_at` (`DateTime(timezone=True)`, not null, indexed)

- **`import_mappings`**
  - `id` (`Integer`, PK, autoincrement)
  - `name` (`String(120)`, unique, not null)
  - `mapping_json` (`Text`, not null)
  - `created_by` (`Integer`, FK → `users.id` ON DELETE SET NULL, nullable)
  - `created_at` (`DateTime(timezone=True)`, not null)

- **`import_jobs`**
  - `id` (`Integer`, PK, autoincrement)
  - `filename` (`String(255)`, not null)
  - `mode` (`String(30)`, not null) — `'skip'` | `'update'` | `'create_new'`
  - `status` (`String(30)`, not null) — `'committed'` | `'undone'`
  - `created_count` (`Integer`, not null, default `0`)
  - `updated_count` (`Integer`, not null, default `0`)
  - `skipped_count` (`Integer`, not null, default `0`)
  - `created_by` (`Integer`, FK → `users.id` ON DELETE SET NULL, nullable)
  - `created_at` (`DateTime(timezone=True)`, not null)
  - `undone_at` (`DateTime(timezone=True)`, nullable)

- **`import_job_rows`**
  - `id` (`Integer`, PK, autoincrement)
  - `job_id` (`Integer`, FK → `import_jobs.id` ON DELETE CASCADE, not null, indexed)
  - `object_id` (`Integer`, FK → `objects.id` ON DELETE SET NULL, nullable)
  - `operation` (`String(20)`, not null) — `'created'` | `'updated'`
  - `previous_state_json` (`Text`, nullable) — snapshot before update so undo can restore prior values
