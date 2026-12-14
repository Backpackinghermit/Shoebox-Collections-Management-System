"""Shared pytest fixtures for isolated app and database testing."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def app_instance(tmp_path: Path):
    """Create a fresh FastAPI app backed by an isolated temp data directory."""
    data_dir = tmp_path / "collection_data"
    return create_app(data_dir=data_dir, auto_migrate=True, enable_scheduler=False)


@pytest.fixture()
def client(app_instance) -> TestClient:
    """Return a TestClient bound to the isolated app."""
    with TestClient(app_instance, follow_redirects=False) as c:
        yield c
