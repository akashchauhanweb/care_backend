"""Demo sign-in accounts for the CARE demo (idempotent).

Run from the care_backend directory:

    PYTHONPATH=. python scripts/seed_demo_accounts.py

Does two things, both safe to re-run:

  1. yun.agent  — sets the password to 'Admin#123456' (keeps its existing
     TRIPS_AND_BOOKINGS permission level; the account is seeded by seed_demo_v2).
  2. Ben Okafor (passenger 140, an onboarded CARE Aurora group lead) — makes sure
     his CARE Wallet exists and holds at least $500, so the passenger portal has a
     balance to show in the demo. His bookings, packages and entertainment
     reservations already come from seed_demo_v2.

Actor for the audit triggers is the root admin (account 1), matching seed_demo_v2.
Re-run after any reseed (seed_demo_v2 rebuilds the data these rows sit on).
"""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utilities import db, security  # noqa: E402

ADMIN_ID = 1
YUN_USERNAME = "yun.agent"
YUN_PASSWORD = "Admin#123456"
BEN_PASSENGER_ID = 140
WALLET_TARGET = Decimal("500.00")


def main() -> None:
    with db.transaction() as cur:
        # Attribute AK_USER_ACCOUNT audit-trigger rows to the admin.
        cur.execute("SET @ak_actor_id = %s", (ADMIN_ID,))
        cur.execute("SET @ak_actor_name = 'admin@care.test'")

        _set_yun_password(cur)
        _ensure_ben_wallet(cur)


def _set_yun_password(cur) -> None:
    cur.execute(
        "SELECT ACCOUNT_ID, PASSWORD_HASH FROM AK_USER_ACCOUNT WHERE USERNAME = %s",
        (YUN_USERNAME,),
    )
    row = cur.fetchone()
    if not row:
        print(f"'{YUN_USERNAME}' not found — run scripts/seed_demo_v2.py first. Skipping.")
        return
    if security.verify_password(YUN_PASSWORD, row["PASSWORD_HASH"]):
        print(f"'{YUN_USERNAME}' password already set. Nothing to do.")
        return
    cur.execute(
        "UPDATE AK_USER_ACCOUNT SET PASSWORD_HASH = %s, IS_ACTIVE = 'T', MUST_CHANGE_PASSWORD = 'F' "
        "WHERE ACCOUNT_ID = %s",
        (security.hash_password(YUN_PASSWORD), row["ACCOUNT_ID"]),
    )
    print(f"'{YUN_USERNAME}' password set to the demo credential.")


def _ensure_ben_wallet(cur) -> None:
    cur.execute("SELECT FIRST_NAME, LAST_NAME FROM AK_PASSENGER WHERE PASSENGER_ID = %s", (BEN_PASSENGER_ID,))
    p = cur.fetchone()
    if not p:
        print(f"passenger {BEN_PASSENGER_ID} not found — run scripts/seed_demo_v2.py first. Skipping.")
        return
    name = f"{p['FIRST_NAME']} {p['LAST_NAME']}"

    cur.execute("SELECT WALLET_ID, BALANCE_USD FROM AK_WALLET WHERE PASSENGER_ID = %s FOR UPDATE", (BEN_PASSENGER_ID,))
    w = cur.fetchone()
    if not w:
        cur.execute(
            "INSERT INTO AK_WALLET (PASSENGER_ID, BALANCE_USD, CREATED_AT, UPDATED_AT) VALUES (%s, 0.00, NOW(), NOW())",
            (BEN_PASSENGER_ID,),
        )
        wallet_id = cur.lastrowid
        balance = Decimal("0.00")
    else:
        wallet_id = w["WALLET_ID"]
        balance = Decimal(w["BALANCE_USD"])

    if balance >= WALLET_TARGET:
        print(f"{name}: wallet already ${balance:.2f} (>= ${WALLET_TARGET:.2f}). Nothing to do.")
        return

    topup = WALLET_TARGET - balance
    new_balance = WALLET_TARGET
    cur.execute("UPDATE AK_WALLET SET BALANCE_USD = %s, UPDATED_AT = NOW() WHERE WALLET_ID = %s", (new_balance, wallet_id))
    cur.execute(
        "INSERT INTO AK_WALLET_TXN (WALLET_ID, TXN_TYPE, AMOUNT_USD, BALANCE_AFTER_USD, NOTE, CREATED_AT, CREATED_BY) "
        "VALUES (%s, 'TOPUP', %s, %s, %s, NOW(), %s)",
        (wallet_id, topup, new_balance, "Added at the desk", ADMIN_ID),
    )
    print(f"{name}: wallet topped up ${topup:.2f} to ${new_balance:.2f}.")


if __name__ == "__main__":
    main()
