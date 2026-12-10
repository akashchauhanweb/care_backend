"""Seed the first ADMIN staff account (handoff: "the first admin is seeded").

Idempotent on username. Run once from the care_backend directory:

    python scripts/seed_admin.py <username> <password> <first_name> <last_name>

Example:
    python scripts/seed_admin.py admin@care.test 'Admin#12345' Care Admin

The account is created with MUST_CHANGE_PASSWORD='F' (the seeder sets the password
directly) and CREATED_BY=NULL (no creator — this is the root admin).
"""
import os
import sys

# Make the care_backend package importable when run as a script.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utilities import db, security  # noqa: E402


def seed_admin(username: str, password: str, first_name: str, last_name: str) -> None:
    existing = db.query_one(
        "SELECT ACCOUNT_ID FROM AK_USER_ACCOUNT WHERE USERNAME = %s", (username,)
    )
    if existing:
        print(f"Admin '{username}' already exists (ACCOUNT_ID={existing['ACCOUNT_ID']}). Nothing to do.")
        return

    password_hash = security.hash_password(password)
    with db.transaction() as cur:
        cur.execute(
            """
            INSERT INTO AK_USER_ACCOUNT
                (USERNAME, PASSWORD_HASH, IS_ACTIVE, MUST_CHANGE_PASSWORD,
                 CREATED_DATE, CREATED_BY, ACCOUNT_TYPE)
            VALUES (%s, %s, 'T', 'F', NOW(), NULL, 'STAFF')
            """,
            (username, password_hash),
        )
        account_id = cur.lastrowid
        cur.execute(
            """
            INSERT INTO AK_STAFF_ACCOUNT (ACCOUNT_ID, FIRST_NAME, LAST_NAME, PERMISSION_LEVEL)
            VALUES (%s, %s, %s, 'ADMIN')
            """,
            (account_id, first_name, last_name),
        )
    print(f"Seeded ADMIN '{username}' (ACCOUNT_ID={account_id}).")


if __name__ == "__main__":
    if len(sys.argv) != 5:
        print("Usage: python scripts/seed_admin.py <username> <password> <first_name> <last_name>")
        sys.exit(1)
    seed_admin(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4])
