"""Additive migration: account security question for password recovery (D-039).

Security hardening (bonus tier). Adds a self-service password-recovery path built on
a security question + answer:

  * SECURITY_QUESTION     VARCHAR(255) NULL  - the question text (plaintext; not secret)
  * SECURITY_ANSWER_HASH  VARCHAR(255) NULL  - bcrypt hash of the normalized answer
                                               (trim + lowercase), never plaintext -
                                               same treatment as PASSWORD_HASH

Both nullable: accounts created before this feature have no question until they set one
on first sign-in, or until the default seed below fills them.

up():
  1. Adds the two columns if absent (idempotent - MySQL has no ADD COLUMN IF NOT EXISTS,
     so we check information_schema first).
  2. Seeds a DEFAULT question for every account PAST first sign-in (MUST_CHANGE_PASSWORD
     = 'F') that has no question yet: "Who is your best friend?" / answer "God". These
     are the accounts that will never pass through the first-sign-in setup (admin, agent,
     already-onboarded passengers), so without a seed they would have no recovery path.
     Accounts still on first sign-in (MUST_CHANGE_PASSWORD = 'T') are left NULL on
     purpose - they set their own question + answer when they choose their password.
     Idempotent: only rows with SECURITY_QUESTION IS NULL are touched, so re-running
     never overwrites an answer a user has set.

down(): drops both columns.

The answer hash is computed at runtime from the literal answer via security.hash_answer
(the same pattern seed_data.py uses for passwords) - no hash is hand-written here.

RDS note: plain DDL/DML, no SUPER needed (unlike triggers/functions).

Run from care_backend:
    PYTHONPATH=. python scripts/migrate_security_question.py          # add + seed
    PYTHONPATH=. python scripts/migrate_security_question.py --down   # drop columns
"""
import sys

from config import settings
from utilities import db, security

DEFAULT_QUESTION = "Who is your best friend?"
DEFAULT_ANSWER = "God"

COLUMNS = [
    ("SECURITY_QUESTION", "VARCHAR(255) NULL COMMENT 'Password-recovery question (plaintext; not secret)'"),
    ("SECURITY_ANSWER_HASH", "VARCHAR(255) NULL COMMENT 'Bcrypt hash of the normalized recovery answer; never plaintext'"),
]


def _column_exists(name: str) -> bool:
    row = db.query_one(
        """
        SELECT 1 AS ok FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = 'AK_USER_ACCOUNT' AND COLUMN_NAME = %s
        """,
        (settings.DB_NAME, name),
    )
    return bool(row)


def up() -> None:
    print(f"Security-question columns on AK_USER_ACCOUNT in `{settings.DB_NAME}` on {settings.DB_HOST}")
    for name, decl in COLUMNS:
        if _column_exists(name):
            print(f"  = {name} already present")
        else:
            db.execute(f"ALTER TABLE AK_USER_ACCOUNT ADD COLUMN {name} {decl}")
            print(f"  + {name} added")

    # Seed the default question/answer for onboarded accounts with no question yet.
    answer_hash = security.hash_answer(DEFAULT_ANSWER)
    seeded = db.execute(
        """
        UPDATE AK_USER_ACCOUNT
        SET SECURITY_QUESTION = %s, SECURITY_ANSWER_HASH = %s
        WHERE SECURITY_QUESTION IS NULL AND MUST_CHANGE_PASSWORD = 'F'
        """,
        (DEFAULT_QUESTION, answer_hash),
    )
    print(f"  ~ default question seeded for {seeded} onboarded account(s) "
          f"(MUST_CHANGE_PASSWORD='F', no question yet)")
    print("Done.")


def down() -> None:
    print(f"Dropping security-question columns from AK_USER_ACCOUNT in `{settings.DB_NAME}`")
    for name, _ in COLUMNS:
        if _column_exists(name):
            db.execute(f"ALTER TABLE AK_USER_ACCOUNT DROP COLUMN {name}")
            print(f"  - {name} dropped")
        else:
            print(f"  = {name} not present")
    print("Done.")


if __name__ == "__main__":
    (down if "--down" in sys.argv else up)()
