"""Add the Guess the Price columns that db.create_all() won't add to existing tables.

Additive only and safe to re-run: each column is added only if it's missing.
Run from the repo root:  venv/Scripts/python.exe scripts/migrate_guess_game_columns.py [--dry-run]
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sqlalchemy import inspect, text  # noqa: E402

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402

COLUMNS = {
    'game_listings': [
        ('wayber_guess', 'BIGINT NULL'),
        ('wayber_model', 'VARCHAR(40) NULL'),
        ('zillow_guess', 'BIGINT NULL'),
    ],
    'game_guesses': [
        ('intent', 'VARCHAR(20) NULL'),
        ('marketing_optin', 'BOOLEAN NOT NULL DEFAULT FALSE'),
        ('utm_source', 'VARCHAR(100) NULL'),
        ('utm_medium', 'VARCHAR(100) NULL'),
        ('utm_campaign', 'VARCHAR(100) NULL'),
        ('utm_content', 'VARCHAR(100) NULL'),
        ('country', 'VARCHAR(2) NULL'),
        ('region', 'VARCHAR(10) NULL'),
    ],
}


def main(dry_run):
    app = create_app()
    if isinstance(app, tuple):
        app = app[0]
    with app.app_context():
        inspector = inspect(db.engine)
        for table, columns in COLUMNS.items():
            existing = {c['name'] for c in inspector.get_columns(table)}
            for name, ddl in columns:
                if name in existing:
                    print(f"{table}.{name}: already there")
                    continue
                sql = f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"
                print(("would run: " if dry_run else "running: ") + sql)
                if not dry_run:
                    db.session.execute(text(sql))
        if not dry_run:
            db.session.commit()


if __name__ == '__main__':
    main('--dry-run' in sys.argv)
