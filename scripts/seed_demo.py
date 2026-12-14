"""CLI script to populate ~200 realistic demo objects with placeholder images."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import load_config
from app.database import create_db_engine, create_session_factory
from app.main import run_migrations
from app.services.seed_service import seed_demo_data


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed demo collection objects.")
    parser.add_argument("--data-dir", default=None, help="Path to data directory")
    parser.add_argument("--count", type=int, default=200, help="Number of objects to seed")
    args = parser.parse_args()

    cfg = load_config(args.data_dir)
    run_migrations(cfg)
    engine = create_db_engine(cfg.database_url)
    session_factory = create_session_factory(engine)
    with session_factory() as db:
        created = seed_demo_data(db, cfg, count=args.count, generate_images=True)
    print(f"Seeded {created} demo objects into {cfg.data_dir}")


if __name__ == "__main__":
    main()
