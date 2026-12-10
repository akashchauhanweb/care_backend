"""Globally-unique guest-group names (B4).

Group names were `{leadPassengerId}-party`, so a lead who sails several voyages had
several identically-named groups (e.g. "90-party" appeared 8 times). A booking
agent could not tell them apart, and nothing stopped a new booking reusing a name.

This renames every existing group to the system slug
`{leadLastName}-party-{voyageName}` (lowercase, hyphenated; a `-2`, `-3`… counter
on collision), then adds UNIQUE(GROUP_NAME) so no two groups can ever share a name
again. Rename first, constraint second — the constraint cannot be added while the
duplicates still exist. The live create_group assigns the same slug going forward.

Deterministic (ordered by GROUP_ID) so a re-run produces the same names, and the
UNIQUE add is skipped if already present — safe to re-run.

Run from the care_backend directory so `config` (.env) loads:
    .venv/bin/python scripts/migrate_group_name_unique.py
"""
from config import settings
from utilities import db
from utilities.slug import group_base_slug, unique_slug


def _unique_index_exists(table: str, index: str) -> bool:
    return db.query_one(
        """
        SELECT 1 FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND INDEX_NAME = %s
        """,
        (settings.DB_NAME, table, index),
    ) is not None


def main() -> None:
    print(f"Migrating schema `{settings.DB_NAME}` on {settings.DB_HOST} (B4, unique group names)")

    # One row per group with its lead's last name (fall back to any member, then a generic base)
    # and its voyage name. LEFT JOINs so a group missing a lead or members is still handled.
    groups = db.query(
        """
        SELECT g.GROUP_ID,
               t.TRIP_NAME,
               COALESCE(lead_p.LAST_NAME, any_p.LAST_NAME) AS LAST_NAME
        FROM AK_GUEST_GROUP g
        JOIN AK_TRIP t ON t.TRIP_ID = g.TRIP_ID
        LEFT JOIN AK_GROUP_MEMBER lead_m
               ON lead_m.GROUP_ID = g.GROUP_ID AND lead_m.IS_LEAD = 'T'
        LEFT JOIN AK_PASSENGER lead_p ON lead_p.PASSENGER_ID = lead_m.PASSENGER_ID
        LEFT JOIN AK_GROUP_MEMBER any_m
               ON any_m.GROUP_ID = g.GROUP_ID
              AND any_m.PASSENGER_ID = (
                    SELECT MIN(PASSENGER_ID) FROM AK_GROUP_MEMBER WHERE GROUP_ID = g.GROUP_ID
              )
        LEFT JOIN AK_PASSENGER any_p ON any_p.PASSENGER_ID = any_m.PASSENGER_ID
        GROUP BY g.GROUP_ID, t.TRIP_NAME, LAST_NAME
        ORDER BY g.GROUP_ID
        """
    )

    taken: set[str] = set()
    renames: list[tuple[str, int]] = []
    for g in groups:
        base = group_base_slug(g["LAST_NAME"] or "", g["TRIP_NAME"] or "")
        name = unique_slug(base, taken)
        taken.add(name)
        renames.append((name, g["GROUP_ID"]))

    with db.transaction() as cur:
        for name, gid in renames:
            cur.execute("UPDATE AK_GUEST_GROUP SET GROUP_NAME = %s WHERE GROUP_ID = %s", (name, gid))
    print(f"  + renamed {len(renames)} group(s) to unique slugs")

    if _unique_index_exists("AK_GUEST_GROUP", "uq_group_name"):
        print("  = UNIQUE(GROUP_NAME) already present; skipping")
    else:
        db.execute("ALTER TABLE AK_GUEST_GROUP ADD CONSTRAINT uq_group_name UNIQUE (GROUP_NAME)")
        print("  + UNIQUE(GROUP_NAME) added")

    sample = db.query("SELECT GROUP_NAME FROM AK_GUEST_GROUP ORDER BY GROUP_ID LIMIT 6")
    print("  sample:", [s["GROUP_NAME"] for s in sample])


if __name__ == "__main__":
    main()
