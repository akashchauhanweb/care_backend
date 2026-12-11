"""Additive migration: CHECK constraint on AK_SHIP.IS_LOCKED (D-050).

AK_SHIP.IS_LOCKED was added later (migrate_ship_lock.py) without the IN ('T','F')
CHECK that the Part-1 boolean flags carry (e.g. AK_USER_ACCOUNT.IS_ACTIVE). This
adds it so the column cannot hold a value outside {'T','F'} at the DB level.

Idempotent (checks information_schema first; refuses if existing data would fail
the constraint). Pass --down to drop it.

Run from the care_backend directory so `config` (.env) loads:
    .venv/bin/python scripts/migrate_ship_lock_check.py          # add
    .venv/bin/python scripts/migrate_ship_lock_check.py --down   # drop
"""
import sys

from config import settings
from utilities import db

CONSTRAINT = "AK_CHK_SHIP_LOCKED"


def _exists() -> bool:
    return db.query_one(
        """
        SELECT 1 FROM information_schema.TABLE_CONSTRAINTS
        WHERE CONSTRAINT_SCHEMA = %s AND TABLE_NAME = 'AK_SHIP' AND CONSTRAINT_NAME = %s
        """,
        (settings.DB_NAME, CONSTRAINT),
    ) is not None


def up() -> None:
    print(f"Adding {CONSTRAINT} to AK_SHIP in `{settings.DB_NAME}` on {settings.DB_HOST}")
    if _exists():
        print(f"  = {CONSTRAINT} already present; nothing to do.")
        return
    bad = db.query_one("SELECT COUNT(*) AS c FROM AK_SHIP WHERE IS_LOCKED NOT IN ('T', 'F')")["c"]
    if bad:
        raise SystemExit(f"Refusing: {bad} AK_SHIP row(s) have IS_LOCKED outside ('T','F'); fix them first.")
    db.execute(f"ALTER TABLE AK_SHIP ADD CONSTRAINT {CONSTRAINT} CHECK (IS_LOCKED IN ('T', 'F'))")
    print(f"  + {CONSTRAINT} added")


def down() -> None:
    print(f"Dropping {CONSTRAINT} from AK_SHIP in `{settings.DB_NAME}`")
    if not _exists():
        print(f"  = {CONSTRAINT} not present; nothing to drop.")
        return
    db.execute(f"ALTER TABLE AK_SHIP DROP CHECK {CONSTRAINT}")
    print(f"  - {CONSTRAINT} dropped")


if __name__ == "__main__":
    (down if "--down" in sys.argv else up)()
