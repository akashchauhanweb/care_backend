"""Additive migration for UI-wiring Phase 3d (D-029): make entertainment check-in
and payment refunds persistable.

Part 1 modelled the *intent* (AK_ENTERTAINMENT.FEE_USD is "chargeable at check-in")
but gave no columns to record a check-in event or a refund. This adds, additively and
idempotently (safe to re-run), nullable/default columns only — no existing data moves:

  AK_ENT_RESERVATION_GUEST
    + CHECKED_IN_AT    DATETIME     NULL   -- server time a guest was checked in; NULL = not yet
    + FEE_APPLIED_USD  DECIMAL(8,2) NULL   -- fee actually charged at check-in (defaults to catalog FEE_USD, staff-overridable)
    + CK_ENTRESG_FEE   CHECK (FEE_APPLIED_USD IS NULL OR FEE_APPLIED_USD >= 0)

  AK_PAYMENT
    + PAYMENT_TYPE     VARCHAR(10)  NOT NULL DEFAULT 'PAYMENT'  -- 'PAYMENT' | 'REFUND'
    + CK_PAY_TYPE      CHECK (PAYMENT_TYPE IN ('PAYMENT','REFUND'))

Run from the care_backend directory so `config` (.env) loads:
    .venv/bin/python scripts/migrate_3d_checkin_refund.py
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


def _constraint_exists(table: str, name: str) -> bool:
    return db.query_one(
        """
        SELECT 1 FROM information_schema.TABLE_CONSTRAINTS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND CONSTRAINT_NAME = %s
        """,
        (settings.DB_NAME, table, name),
    ) is not None


def _add_column(table: str, column: str, ddl: str) -> None:
    if _column_exists(table, column):
        print(f"  = {table}.{column} already present; skipping")
        return
    db.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
    print(f"  + {table}.{column} added")


def _add_constraint(table: str, name: str, check: str) -> None:
    if _constraint_exists(table, name):
        print(f"  = {table} constraint {name} already present; skipping")
        return
    db.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({check})")
    print(f"  + {table} constraint {name} added")


def main() -> None:
    print(f"Migrating schema `{settings.DB_NAME}` on {settings.DB_HOST} (D-029)")

    print("AK_ENT_RESERVATION_GUEST — check-in columns")
    _add_column(
        "AK_ENT_RESERVATION_GUEST", "CHECKED_IN_AT",
        "CHECKED_IN_AT DATETIME NULL COMMENT 'Server time this guest was checked in; NULL = not yet'",
    )
    _add_column(
        "AK_ENT_RESERVATION_GUEST", "FEE_APPLIED_USD",
        "FEE_APPLIED_USD DECIMAL(8,2) NULL COMMENT 'Fee charged at check-in; defaults to the activity FEE_USD, staff-overridable'",
    )
    _add_constraint(
        "AK_ENT_RESERVATION_GUEST", "CK_ENTRESG_FEE",
        "FEE_APPLIED_USD IS NULL OR FEE_APPLIED_USD >= 0",
    )

    print("AK_PAYMENT — refund type")
    _add_column(
        "AK_PAYMENT", "PAYMENT_TYPE",
        "PAYMENT_TYPE VARCHAR(10) NOT NULL DEFAULT 'PAYMENT' COMMENT 'PAYMENT (default) or REFUND; amount stays > 0 either way'",
    )
    _add_constraint(
        "AK_PAYMENT", "CK_PAY_TYPE",
        "PAYMENT_TYPE IN ('PAYMENT','REFUND')",
    )

    print("Done.")


if __name__ == "__main__":
    main()
