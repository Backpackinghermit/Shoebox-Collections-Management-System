"""Tests for Alembic migrations and SQLite WAL / foreign-key pragmas."""

from __future__ import annotations

from sqlalchemy import inspect, text


def test_sqlite_wal_and_foreign_keys_enabled(app_instance):
    engine = app_instance.state.engine
    with engine.connect() as conn:
        journal_mode = conn.execute(text("PRAGMA journal_mode;")).scalar_one()
        fk_enabled = conn.execute(text("PRAGMA foreign_keys;")).scalar_one()
    assert str(journal_mode).lower() == "wal"
    assert fk_enabled == 1


def test_all_module_tables_created_on_initial_migration(app_instance):
    inspector = inspect(app_instance.state.engine)
    tables = set(inspector.get_table_names())
    expected = {
        "app_settings",
        "users",
        "user_sessions",
        "locations",
        "location_history",
        "clients",
        "objects",
        "custom_field_definitions",
        "custom_field_values",
        "object_images",
        "object_documents",
        "condition_reports",
        "custody_receipts",
        "treatment_records",
        "vocabularies",
        "vocabulary_terms",
        "lists",
        "list_items",
        "recent_object_views",
        "audit_logs",
        "import_mappings",
        "import_jobs",
        "import_job_rows",
    }
    missing = expected - tables
    assert not missing, f"Missing expected tables: {missing}"
    removed = {
        "feature_flags",
        "exhibitions",
        "exhibition_objects",
        "loans",
        "loan_objects",
        "loan_documents",
        "accessions",
    }
    assert not (removed & tables), f"Removed tables should not exist: {removed & tables}"
