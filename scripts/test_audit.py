"""Functional test for the audit trail (D-044).

Residue-safe: the trigger checks run inside a transaction that is rolled back, and the
app-level checks delete the marker rows they create. Nothing is left in AK_AUDIT_LOG.

Run from the care_backend directory:
    PYTHONPATH=. python scripts/test_audit.py
"""
from services import admin_service
from utilities import audit, db

PASS = 0
FAIL = 0


def check(label: str, cond: bool) -> None:
    global PASS, FAIL
    print(("  ok   " if cond else "  FAIL ") + label)
    PASS += bool(cond)
    FAIL += (not cond)


def _an_account_id() -> int:
    return db.query_one("SELECT MIN(ACCOUNT_ID) AS id FROM AK_USER_ACCOUNT")["id"]


def test_trigger_layer(actor_id: int) -> None:
    print("TRIGGER layer (AK_PAYMENT insert + delete):")
    conn = db.get_connection()
    conn.begin()
    cur = conn.cursor()
    try:
        cur.execute("SET @ak_actor_id = %s, @ak_actor_name = 'tester'", (actor_id,))
        gid = db.query_one("SELECT GROUP_ID FROM AK_GUEST_GROUP LIMIT 1")["GROUP_ID"]
        cur.execute(
            "INSERT INTO AK_PAYMENT (GROUP_ID, PAYMENT_DATE, AMOUNT_USD, PAYMENT_METHOD, PAYMENT_TYPE) "
            "VALUES (%s, CURDATE(), 3.33, 'CASH', 'PAYMENT')", (gid,))
        pid = cur.lastrowid
        cur.execute(
            "SELECT SOURCE, ACTION, ACTOR_ACCOUNT_ID, ACTOR_USERNAME, DETAILS "
            "FROM AK_AUDIT_LOG WHERE TARGET_TYPE='PAYMENT' AND TARGET_ID=%s", (pid,))
        row = cur.fetchone()
        check("insert fires a TRIGGER PAYMENT_INSERT row",
              bool(row) and row["SOURCE"] == "TRIGGER" and row["ACTION"] == "PAYMENT_INSERT")
        check("trigger captured the actor from the session variable",
              bool(row) and row["ACTOR_ACCOUNT_ID"] == actor_id and row["ACTOR_USERNAME"] == "tester")
        cur.execute("DELETE FROM AK_PAYMENT WHERE PAYMENT_ID=%s", (pid,))
        cur.execute(
            "SELECT ACTION FROM AK_AUDIT_LOG WHERE TARGET_TYPE='PAYMENT' AND TARGET_ID=%s AND ACTION='PAYMENT_DELETE'",
            (pid,))
        check("void (delete) fires a TRIGGER PAYMENT_DELETE row", cur.fetchone() is not None)
    finally:
        conn.rollback()  # undo the payment AND its audit rows — no residue


def test_app_layer(actor_id: int) -> None:
    print("APP layer (utilities.audit.record):")
    marker = "audit-selftest-marker"
    audit.record("TEST_EVENT", actor_id=actor_id, actor_name="tester", target_type="SESSION", details=marker)
    row = db.query_one("SELECT AUDIT_ID, SOURCE, ACTION FROM AK_AUDIT_LOG WHERE DETAILS=%s", (marker,))
    check("record() writes a SOURCE='APP' row",
          bool(row) and row["SOURCE"] == "APP" and row["ACTION"] == "TEST_EVENT")
    if row:
        db.execute("DELETE FROM AK_AUDIT_LOG WHERE AUDIT_ID=%s", (row["AUDIT_ID"],))
    check("marker cleaned up",
          db.query_one("SELECT COUNT(*) AS c FROM AK_AUDIT_LOG WHERE DETAILS=%s", (marker,))["c"] == 0)


def test_read_filters(actor_id: int) -> None:
    print("READ endpoint (admin_service.list_audit filters):")
    audit.record("TEST_A", actor_id=actor_id, actor_name="tester", details="f1")
    audit.record("TEST_B", actor_id=actor_id, actor_name="tester", details="f2")
    try:
        res = admin_service.list_audit(_=None, action="TEST_A", limit=10)
        check("filter by action returns only that action",
              res["total"] >= 1 and all(d["action"] == "TEST_A" for d in res["data"]))
        res2 = admin_service.list_audit(_=None, source="APP", actor="tester", limit=50)
        check("filter by source + actor returns APP rows for that actor",
              all(d["source"] == "APP" and d["actor_username"] == "tester" for d in res2["data"]))
        check("facets expose the available actions",
              "TEST_A" in res["facets"]["actions"] and "APP" in res["facets"]["sources"])
    finally:
        db.execute("DELETE FROM AK_AUDIT_LOG WHERE ACTION IN ('TEST_A','TEST_B')")


if __name__ == "__main__":
    aid = _an_account_id()
    test_trigger_layer(aid)
    test_app_layer(aid)
    test_read_filters(aid)
    print(f"\n{PASS} passed, {FAIL} failed")
    raise SystemExit(1 if FAIL else 0)
