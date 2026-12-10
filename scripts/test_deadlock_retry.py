"""Unit test for the retry-on-deadlock wrapper (D-041). No database needed.

Drives db.retry_on_deadlock with fake exceptions to prove the policy:
  - a transaction that deadlocks (1213) or times out on a lock (1205) and then
    succeeds is retried to success;
  - one that deadlocks every time ends as a clean 409, not the raw driver error;
  - a non-lock OperationalError, and a business-rule HTTPException, propagate on
    the first attempt with no retry;
  - the wrapped handler keeps its signature (so FastAPI dependency injection is
    unaffected) and the real decorated endpoints still expose their path params.

Run: cd care_backend && source .venv/bin/activate && PYTHONPATH=. python scripts/test_deadlock_retry.py
"""
import inspect

import pymysql
from fastapi import HTTPException

from utilities import db
from utilities.db_errors import is_deadlock

PASS, FAIL = "  ok", "  FAIL"
_fails = 0


def check(label: str, cond: bool) -> None:
    global _fails
    print(f"{PASS if cond else FAIL}  {label}")
    if not cond:
        _fails += 1


def op_error(errno: int) -> pymysql.err.OperationalError:
    return pymysql.err.OperationalError(errno, f"fake errno {errno}")


# Zero delay keeps the test instant; a flaky run would reveal real sleeps.
retry = db.retry_on_deadlock(attempts=3, base_delay=0.0, max_delay=0.0)


def main() -> None:
    print("is_deadlock() classification")
    check("1213 (deadlock) is retriable", is_deadlock(op_error(1213)))
    check("1205 (lock wait timeout) is retriable", is_deadlock(op_error(1205)))
    check("1062 (dup key) is NOT retriable", not is_deadlock(pymysql.err.IntegrityError(1062, "dup")))
    check("2013 (lost connection) is NOT retriable", not is_deadlock(op_error(2013)))
    check("a plain ValueError is NOT retriable", not is_deadlock(ValueError("x")))

    print("\nretry behaviour")

    calls = {"n": 0}

    @retry
    def deadlock_twice_then_ok():
        calls["n"] += 1
        if calls["n"] < 3:
            raise op_error(1213)
        return "committed"

    check("succeeds on the 3rd attempt after two deadlocks", deadlock_twice_then_ok() == "committed")
    check("ran exactly 3 times", calls["n"] == 3)

    calls["n"] = 0

    @retry
    def lock_timeout_once_then_ok():
        calls["n"] += 1
        if calls["n"] < 2:
            raise op_error(1205)
        return "committed"

    check("1205 is retried too, then succeeds", lock_timeout_once_then_ok() == "committed")
    check("ran exactly 2 times", calls["n"] == 2)

    calls["n"] = 0

    @retry
    def always_deadlocks():
        calls["n"] += 1
        raise op_error(1213)

    try:
        always_deadlocks()
        check("exhausted retries raises", False)
    except HTTPException as e:
        check("exhausted retries -> clean 409 (not a 500)", e.status_code == 409)
        check("409 detail is caller-friendly", "try again" in e.detail.lower())
    except Exception:
        check("exhausted retries -> HTTPException (not the raw driver error)", False)
    check("gave up after exactly `attempts` tries", calls["n"] == 3)

    calls["n"] = 0

    @retry
    def non_lock_operational():
        calls["n"] += 1
        raise op_error(2013)  # lost connection: a real failure, do not mask it

    try:
        non_lock_operational()
        check("non-lock error propagates", False)
    except pymysql.err.OperationalError as e:
        check("non-lock OperationalError propagates unchanged", e.args[0] == 2013)
    check("non-lock error is NOT retried (ran once)", calls["n"] == 1)

    calls["n"] = 0

    @retry
    def business_conflict():
        calls["n"] += 1
        raise HTTPException(409, detail="Cabin is already booked for this trip")

    try:
        business_conflict()
        check("business HTTPException propagates", False)
    except HTTPException as e:
        check("business-rule 409 propagates unchanged", e.detail.startswith("Cabin is already"))
    check("business conflict is NOT retried (ran once)", calls["n"] == 1)

    print("\nsignature preservation (FastAPI dependency injection)")

    @retry
    def handler(trip_id: int, body: str, _dep: str = "x"):
        return (trip_id, body)

    sig = inspect.signature(handler)
    check("wrapper keeps the handler name", handler.__name__ == "handler")
    check("wrapper keeps the parameter list", list(sig.parameters) == ["trip_id", "body", "_dep"])

    # The real endpoints: their FastAPI-visible signature must still carry the path
    # params, or routing/injection would break.
    from services import booking_service, trip_service, wallet_service

    book_params = list(inspect.signature(booking_service.book_cabin).parameters)
    check("book_cabin still exposes trip_id + body", "trip_id" in book_params and "body" in book_params)
    seg_params = list(inspect.signature(trip_service.set_itinerary).parameters)
    check("set_itinerary still exposes trip_id + body", "trip_id" in seg_params and "body" in seg_params)
    appr_params = list(inspect.signature(wallet_service.approve_payment_request).parameters)
    check("approve_payment_request still exposes request_id", "request_id" in appr_params)

    print()
    if _fails:
        print(f"RESULT: {_fails} check(s) FAILED")
        raise SystemExit(1)
    print("RESULT: all checks passed")


if __name__ == "__main__":
    main()
