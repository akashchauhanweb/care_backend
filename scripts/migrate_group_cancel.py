"""Booking cancellation: add the group STATUS + recreate the one-group-per-trip triggers.

A booking can now be cancelled rather than hard-deleted. Cancellation keeps the
group, its members and its payments as the record, releases its cabins (so they
resell) and clears its packages and entertainment reservations, and optionally
refunds collected money to a wallet. To mark a group cancelled we add an explicit
status to AK_GUEST_GROUP (same additive pattern as AK_SHIP.IS_LOCKED):

  - STATUS        'ACTIVE' (default) | 'CANCELLED'
  - CANCELLED_AT  when it was cancelled (NULL while active)
  - CANCELLED_BY  the user account that cancelled it (NULL while active;
                  ON DELETE SET NULL so removing a staff account keeps history)

Because a cancelled group keeps its members, the one-group-per-trip triggers would
otherwise block re-booking the same voyage. This re-creates both twins with
`AND g.STATUS <> 'CANCELLED'` added, so a cancelled group's memberships no longer
count. The trigger body is kept identical to scripts/migrate_triggers.py's
_ONE_GROUP_BODY (the canonical full-rebuild source); keep the two in sync.

Additive and idempotent (safe to re-run): every existing group becomes 'ACTIVE';
nothing else is touched. Run from the care_backend directory so `config` (.env) loads:
    .venv/bin/python scripts/migrate_group_cancel.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import settings  # noqa: E402
from utilities import db  # noqa: E402

# Mirrors scripts/migrate_triggers.py _ONE_GROUP_BODY (now with the CANCELLED exemption).
_ONE_GROUP_TRIGGER = """
CREATE TRIGGER {name}
BEFORE {event} ON AK_GROUP_MEMBER
FOR EACH ROW
BEGIN
    DECLARE v_trip INT;
    SELECT TRIP_ID INTO v_trip FROM AK_GUEST_GROUP WHERE GROUP_ID = NEW.GROUP_ID;
    IF EXISTS (
        SELECT 1 FROM AK_GROUP_MEMBER gm
        JOIN AK_GUEST_GROUP g ON g.GROUP_ID = gm.GROUP_ID
        WHERE g.TRIP_ID = v_trip
          AND gm.PASSENGER_ID = NEW.PASSENGER_ID
          AND gm.GROUP_ID <> NEW.GROUP_ID
          AND g.STATUS <> 'CANCELLED'
    ) THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = '409 Passenger is already in another group on this trip';
    END IF;
END
"""


def _column_exists(table: str, column: str) -> bool:
    return db.query_one(
        """
        SELECT 1 FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s
        """,
        (settings.DB_NAME, table, column),
    ) is not None


def _constraint_exists(table: str, name: str) -> bool:
    return db.query_one(
        """
        SELECT 1 FROM information_schema.TABLE_CONSTRAINTS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND CONSTRAINT_NAME = %s
        """,
        (settings.DB_NAME, table, name),
    ) is not None


def main() -> None:
    print(f"Migrating schema `{settings.DB_NAME}` on {settings.DB_HOST} (booking cancellation)")

    # 1) STATUS column + its CHECK.
    if _column_exists("AK_GUEST_GROUP", "STATUS"):
        print("  = AK_GUEST_GROUP.STATUS already present; skipping add")
    else:
        db.execute("ALTER TABLE AK_GUEST_GROUP ADD COLUMN STATUS VARCHAR(10) NOT NULL DEFAULT 'ACTIVE'")
        print("  + AK_GUEST_GROUP.STATUS added (default 'ACTIVE')")
    if _constraint_exists("AK_GUEST_GROUP", "AK_CHK_GROUP_STATUS"):
        print("  = CHECK AK_CHK_GROUP_STATUS already present; skipping add")
    else:
        db.execute(
            "ALTER TABLE AK_GUEST_GROUP ADD CONSTRAINT AK_CHK_GROUP_STATUS "
            "CHECK (STATUS IN ('ACTIVE','CANCELLED'))"
        )
        print("  + CHECK AK_CHK_GROUP_STATUS added")

    # 2) CANCELLED_AT / CANCELLED_BY.
    if _column_exists("AK_GUEST_GROUP", "CANCELLED_AT"):
        print("  = AK_GUEST_GROUP.CANCELLED_AT already present; skipping add")
    else:
        db.execute("ALTER TABLE AK_GUEST_GROUP ADD COLUMN CANCELLED_AT DATETIME NULL")
        print("  + AK_GUEST_GROUP.CANCELLED_AT added")
    if _column_exists("AK_GUEST_GROUP", "CANCELLED_BY"):
        print("  = AK_GUEST_GROUP.CANCELLED_BY already present; skipping add")
    else:
        db.execute("ALTER TABLE AK_GUEST_GROUP ADD COLUMN CANCELLED_BY INT NULL")
        print("  + AK_GUEST_GROUP.CANCELLED_BY added")
    if _constraint_exists("AK_GUEST_GROUP", "FK_GROUP_CANCELLED_BY"):
        print("  = FK_GROUP_CANCELLED_BY already present; skipping add")
    else:
        db.execute(
            "ALTER TABLE AK_GUEST_GROUP ADD CONSTRAINT FK_GROUP_CANCELLED_BY "
            "FOREIGN KEY (CANCELLED_BY) REFERENCES AK_USER_ACCOUNT (ACCOUNT_ID) ON DELETE SET NULL"
        )
        print("  + FK_GROUP_CANCELLED_BY added (ON DELETE SET NULL)")

    # 3) Re-create the one-group-per-trip triggers so cancelled memberships don't block re-booking.
    for name, event in (
        ("AK_TRG_GROUP_MEMBER_ONE_GROUP", "INSERT"),
        ("AK_TRG_GROUP_MEMBER_ONE_GROUP_UPD", "UPDATE"),
    ):
        db.execute(f"DROP TRIGGER IF EXISTS {name}")
        db.execute(_ONE_GROUP_TRIGGER.format(name=name, event=event).strip())
        print(f"  ~ {name} re-created (ignores CANCELLED groups)")

    total = db.query_one("SELECT COUNT(*) c FROM AK_GUEST_GROUP")["c"]
    active = db.query_one("SELECT COUNT(*) c FROM AK_GUEST_GROUP WHERE STATUS = 'ACTIVE'")["c"]
    print(f"  done: {active} of {total} groups ACTIVE")


if __name__ == "__main__":
    main()
