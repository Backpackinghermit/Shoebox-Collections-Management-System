"""CLI script to populate ~200 realistic demo objects with placeholder images."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select

from app.config import load_config
from app.database import create_db_engine, create_session_factory
from app.main import run_migrations
from app.models import CollectionObject, User
from app.services.seed_service import seed_demo_data
from app.services.setup_service import is_setup_completed


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed demo collection objects into an isolated test data directory.")
    parser.add_argument(
        "--data-dir",
        required=True,
        help="Path to target demo data directory (required to avoid polluting live collection data)",
    )
    parser.add_argument("--count", type=int, default=200, help="Number of objects to seed")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow seeding into an existing initialized or non-empty database",
    )
    args = parser.parse_args()

    cfg = load_config(args.data_dir)
    run_migrations(cfg)
    engine = create_db_engine(cfg.database_url)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as db:
            setup_done = is_setup_completed(db)
            obj_count = int(db.execute(select(func.count(CollectionObject.id))).scalar_one())
            user_count = int(db.execute(select(func.count(User.id))).scalar_one())
            if (setup_done or obj_count > 0 or user_count > 0) and not args.force:
                print(
                    f"Error: Refusing to seed demo data into non-empty database at {cfg.db_path} "
                    f"({obj_count} object(s), {user_count} user(s)). "
                    "Use a fresh --data-dir or pass --force if you intend to modify this database.",
                    file=sys.stderr,
                )
                raise SystemExit(1)
            created = seed_demo_data(db, cfg, count=args.count, generate_images=True)
        print(f"Seeded {created} demo objects into {cfg.data_dir}")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
