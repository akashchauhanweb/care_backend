"""Explicit ship lock (U8): add AK_SHIP.IS_LOCKED.

Until now a ship's structure was "locked" purely by derivation — it was frozen
once any AK_TRIP referenced it. The cruise-line operator asked to make locking an
explicit decision: you lock a ship when its layout is final, and only then does it
appear in the trip planner. This adds the flag that persists that decision.

Additive and idempotent (safe to re-run): adds the column with default 'F', then
backfills 'T' for every ship that already has a trip, so current behaviour (a ship
in use is locked) is preserved exactly. Nothing else is touched.

Run from the care_backend directory so `config` (.env) loads:
    .venv/bin/python scripts/migrate_ship_lock.py
"""
from config import settings
from utilities import db


def _column_exists(table: str, column: str) -> bool:
    return db.query_one(
        """
        SELECT 1 FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s
        """,
        (settings.DB_NAME, table, column),
    ) is not None


def main() -> None:
    print(f"Migrating schema `{settings.DB_NAME}` on {settings.DB_HOST} (U8, ship lock)")

    if _column_exists("AK_SHIP", "IS_LOCKED"):
        print("  = AK_SHIP.IS_LOCKED already present; skipping add")
    else:
        db.execute("ALTER TABLE AK_SHIP ADD COLUMN IS_LOCKED CHAR(1) NOT NULL DEFAULT 'F'")
        print("  + AK_SHIP.IS_LOCKED added (default 'F')")

    # Backfill: any ship that already has a trip stays locked, matching the old derived rule.
    affected = db.execute(
        """
        UPDATE AK_SHIP s
        SET s.IS_LOCKED = 'T'
        WHERE s.IS_LOCKED <> 'T'
          AND EXISTS (SELECT 1 FROM AK_TRIP t WHERE t.SHIP_ID = s.SHIP_ID)
        """
    )
    print(f"  + {affected} ship(s) with trips marked locked")

    locked = db.query_one("SELECT COUNT(*) c FROM AK_SHIP WHERE IS_LOCKED = 'T'")["c"]
    total = db.query_one("SELECT COUNT(*) c FROM AK_SHIP")["c"]
    print(f"  done: {locked} of {total} ships locked")


if __name__ == "__main__":
    main()
