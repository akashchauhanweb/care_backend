"""Read-only checks for the security-question recovery feature (D-039).

Touches no rows (no password/answer is changed here). The full first-sign-in setup and
the forgot-password reset are browser-verified by the user, because they involve typing
a password (which Claude's auto-mode classifier blocks).

Run after migrating:
    PYTHONPATH=. python scripts/test_security_question.py

Checks:
  1. COLUMNS  - SECURITY_QUESTION + SECURITY_ANSWER_HASH exist on AK_USER_ACCOUNT.
  2. SEED     - every onboarded account (MUST_CHANGE_PASSWORD='F') has the default
               question, and its stored hash verifies "God" (and rejects a wrong answer).
  3. SCOPE    - accounts still on first sign-in (MUST_CHANGE_PASSWORD='T') were NOT
               seeded (they set their own on first sign-in), so their question is NULL.
  4. VERIFY   - security.verify_answer is case/space-insensitive ("  gOd ") and the
               hash is not the plaintext answer.
"""
import sys

from config import settings
from utilities import db, security

DEFAULT_Q = "Who is your best friend?"
failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'ok ' if ok else 'FAIL'}] {label}{(' - ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


def test_columns() -> None:
    print("1) COLUMNS")
    rows = db.query(
        """
        SELECT COLUMN_NAME FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = 'AK_USER_ACCOUNT'
          AND COLUMN_NAME IN ('SECURITY_QUESTION','SECURITY_ANSWER_HASH')
        """,
        (settings.DB_NAME,),
    )
    check("both columns present", len(rows) == 2, f"{sorted(r['COLUMN_NAME'] for r in rows)}")


def test_seed() -> None:
    print("2) SEED - onboarded accounts have the default question + answer 'God'")
    rows = db.query(
        """
        SELECT ACCOUNT_ID, USERNAME, SECURITY_QUESTION, SECURITY_ANSWER_HASH
        FROM AK_USER_ACCOUNT WHERE MUST_CHANGE_PASSWORD = 'F'
        """
    )
    check("at least one onboarded account", len(rows) > 0, f"{len(rows)} accounts")
    bad_q = [r["USERNAME"] for r in rows if r["SECURITY_QUESTION"] != DEFAULT_Q]
    # Only count rows the seed is responsible for (default question); a user who later
    # changed their own question is out of scope for this assertion.
    seeded = [r for r in rows if r["SECURITY_QUESTION"] == DEFAULT_Q]
    check("all onboarded accounts carry the default question", not bad_q,
          f"{len(bad_q)} without it: {bad_q[:5]}" if bad_q else f"{len(seeded)} seeded")
    bad_a = [r["USERNAME"] for r in seeded if not security.verify_answer("God", r["SECURITY_ANSWER_HASH"])]
    check("stored hash verifies 'God'", not bad_a, f"{len(bad_a)} fail: {bad_a[:5]}")
    if seeded:
        check("a wrong answer is rejected",
              not security.verify_answer("Satan", seeded[0]["SECURITY_ANSWER_HASH"]))


def test_scope() -> None:
    print("3) SCOPE - first-sign-in accounts were left unseeded")
    row = db.query_one(
        """
        SELECT COUNT(*) AS n FROM AK_USER_ACCOUNT
        WHERE MUST_CHANGE_PASSWORD = 'T' AND SECURITY_QUESTION IS NOT NULL
        """
    )
    check("no MUST_CHANGE='T' account was seeded", row["n"] == 0, f"{row['n']} wrongly seeded")


def test_verify() -> None:
    print("4) VERIFY - normalization + hashing")
    h = security.hash_answer("God")
    check("case/space-insensitive match", security.verify_answer("  gOd ", h))
    check("hash is not the plaintext", h != "God" and "god" not in h.lower())


if __name__ == "__main__":
    print("Testing security-question recovery (read-only; no rows changed)\n")
    test_columns()
    test_seed()
    test_scope()
    test_verify()
    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s) - {failures}")
        sys.exit(1)
    print("All checks passed.")
