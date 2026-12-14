"""Tests for the 200-object demo seed script."""

from __future__ import annotations

from sqlalchemy import func, select

from app.models import CollectionObject, ObjectImage
from app.services.seed_service import seed_demo_data


def test_seed_demo_data_creates_200_objects_with_disk_images(app_instance):
    cfg = app_instance.state.config
    with app_instance.state.session_factory() as db:
        created = seed_demo_data(db, cfg, count=200, generate_images=True)
        assert created == 200

        total = db.execute(select(func.count(CollectionObject.id))).scalar_one()
        assert total == 200

        img = db.execute(select(ObjectImage).limit(1)).scalar_one()
        assert (cfg.media_dir / img.file_path).is_file()
        assert (cfg.media_dir / img.thumb_path).is_file()

        # Idempotent re-run creates 0 additional rows
        assert seed_demo_data(db, cfg, count=200, generate_images=True) == 0
