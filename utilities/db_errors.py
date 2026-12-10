"""Map a database trigger's SIGNAL into a clean HTTP error.

The §7 triggers (scripts/migrate_triggers.py) raise SIGNAL SQLSTATE '45000' whose
MESSAGE_TEXT begins with a 3-digit HTTP status the API should return, a space, then
the human message:

    "409 Ship structure is locked: ..."   -> 409 Conflict
    "400 Passenger does not meet ..."      -> 400 Bad Request

These statuses mirror what the Python app-logic already returns for the same rule, so
a trigger that ever fires through an endpoint yields the same 4xx the app would have.
signal_http strips the prefix and returns the rest as the `detail`.

We carry the status in the text rather than MYSQL_ERRNO because the wire error-code
field is 16-bit: a sentinel like 45409 wraps to a negative value and PyMySQL then
misclassifies the exception. PyMySQL surfaces SQLSTATE '45000' as OperationalError
with errno 1644 (ER_SIGNAL_EXCEPTION); e.args is (1644, message).
"""
import re

from fastapi import HTTPException, status

ER_SIGNAL_EXCEPTION = 1644
_PREFIX = re.compile(r"^(\d{3})\s+(.*)$", re.DOTALL)
_ALLOWED = {400: status.HTTP_400_BAD_REQUEST, 409: status.HTTP_409_CONFLICT}

# Transient lock errors InnoDB raises under write contention. A deadlock (1213)
# aborts and rolls back the whole transaction; a lock-wait timeout (1205) aborts
# the waiting statement, but transaction() rolls the rest back on the exception,
# so by the time either surfaces the transaction is fully undone and the unit of
# work is safe to run again. db.retry_on_deadlock re-runs on exactly these.
ER_LOCK_DEADLOCK = 1213
ER_LOCK_WAIT_TIMEOUT = 1205
_RETRIABLE = {ER_LOCK_DEADLOCK, ER_LOCK_WAIT_TIMEOUT}


def is_deadlock(e: Exception) -> bool:
    """True if `e` is a transient InnoDB lock error worth retrying (1213 / 1205).

    PyMySQL surfaces both as OperationalError with e.args == (errno, message); we
    match on the errno so the check does not depend on the exception class.
    """
    args = getattr(e, "args", None) or ()
    return bool(args) and args[0] in _RETRIABLE


def signal_http(e: Exception) -> HTTPException | None:
    """Return the HTTPException for a trigger SIGNAL, or None if `e` is not one."""
    args = getattr(e, "args", None) or ()
    if not args or args[0] != ER_SIGNAL_EXCEPTION:
        return None
    message = str(args[1]) if len(args) > 1 and args[1] else ""
    m = _PREFIX.match(message)
    if m:
        http_status = _ALLOWED.get(int(m.group(1)), status.HTTP_400_BAD_REQUEST)
        return HTTPException(http_status, detail=m.group(2))
    # A bare SIGNAL with no status prefix: safe default.
    return HTTPException(
        status.HTTP_400_BAD_REQUEST,
        detail=message or "Operation rejected by a database rule",
    )
