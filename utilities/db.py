"""Database access for CARE.

A PyMySQL connection is cached PER THREAD and reused across warm Lambda
invocations (we deliberately avoid RDS Proxy to stay free). Every caller uses
parameterized statements only — never string-format SQL — to prevent SQL
injection.

Why per thread: a single PyMySQL connection is not safe for concurrent use. On
Lambda each warm container serves one request at a time, so one connection is
enough; but the local dev/demo server (uvicorn) runs sync endpoints on a thread
pool, so two overlapping requests sharing one connection corrupt its packet
stream ("Packet sequence number wrong"). A thread-local connection gives each
worker thread its own, which is one connection on Lambda (single thread) and one
per worker under uvicorn. See D-030.
"""
import functools
import logging
import random
import ssl
import threading
import time
from contextlib import contextmanager

import pymysql
from fastapi import HTTPException, status
from pymysql.cursors import DictCursor

from config import settings
from utilities import db_errors

_local = threading.local()
_log = logging.getLogger("care.db")


def _ssl_context() -> ssl.SSLContext | None:
    if not settings.DB_SSL:
        return None
    if not settings.DB_SSL_VERIFY:
        # Fallback: encrypted channel, but no certificate/hostname check.
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    # Verify the RDS server certificate against the pinned Amazon RDS CA bundle and check the
    # hostname (PyMySQL passes DB_HOST as the TLS server_hostname). This is the real protection
    # against a man-in-the-middle on the DB connection.
    ctx = ssl.create_default_context(cafile=settings.DB_SSL_CA or None)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def get_connection() -> pymysql.connections.Connection:
    """Return this thread's live connection, reconnecting if the cached one has dropped."""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.ping(reconnect=True)
            return conn
        except Exception:
            _local.conn = None
    conn = pymysql.connect(
        host=settings.DB_HOST,
        port=settings.DB_PORT,
        user=settings.DB_USER,
        password=settings.DB_PASSWORD,
        database=settings.DB_NAME,
        charset="utf8mb4",
        cursorclass=DictCursor,
        # autocommit ON so each SELECT is its own transaction and always reads the
        # latest committed data. With it off, this long-lived connection would hold
        # one REPEATABLE READ snapshot across requests and serve stale reads until
        # its next write. Multi-statement atomicity is handled by transaction().
        autocommit=True,
        connect_timeout=10,
        ssl=_ssl_context(),
    )
    _local.conn = conn
    return conn


def query(sql: str, params: tuple | dict | None = None) -> list[dict]:
    """Run a SELECT and return all rows as dicts. Params are bound, never formatted."""
    conn = get_connection()
    with conn.cursor() as cur:
        cur.execute(sql, params or ())
        return cur.fetchall()


def query_one(sql: str, params: tuple | dict | None = None) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params: tuple | dict | None = None) -> int:
    """Run an INSERT/UPDATE/DELETE inside a transaction; return affected row count."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            affected = cur.execute(sql, params or ())
        conn.commit()
        return affected
    except Exception:
        conn.rollback()
        raise


def insert(sql: str, params: tuple | dict | None = None) -> int:
    """Run an INSERT in a transaction and return the new AUTO_INCREMENT id."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            new_id = cur.lastrowid
        conn.commit()
        return new_id
    except Exception:
        conn.rollback()
        raise


@contextmanager
def transaction():
    """Atomic multi-statement unit of work.

    Usage:
        with db.transaction() as cur:
            cur.execute(...); cur.execute(...)
    Commits on success, rolls back on any exception. `cur.lastrowid` gives the
    last AUTO_INCREMENT id.
    """
    conn = get_connection()
    conn.begin()  # open an explicit transaction (autocommit is on by default)
    cur = conn.cursor()
    try:
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def retry_on_deadlock(attempts: int = 3, base_delay: float = 0.05, max_delay: float = 0.5):
    """Re-run a transactional write that InnoDB aborted with a deadlock (1213) or
    lock-wait timeout (1205), instead of surfacing it as a 500.

    This completes the pessimistic-locking pass (checklist 1.7): the FOR UPDATE
    hotspots serialize correctly, but under real contention InnoDB may still pick
    one transaction as a deadlock victim and roll it back. Such a transaction did
    no harm — transaction() rolled it fully back — so the right response is to run
    it again, not to fail the request.

    Apply it to a self-contained write handler whose every mutation lives inside a
    db.transaction() block and that has NO side effect outside the database (no
    email, no external call, no consumed iterator), so re-running from the top is
    safe. Pre-transaction reads simply run again against fresh data. Any non-lock
    exception — including an HTTPException raised for a business-rule conflict —
    propagates on the first attempt with no retry. If every attempt deadlocks, the
    caller gets a clean 409 rather than the raw driver error.

    Backoff is exponential with jitter so two colliding callers don't resynchronize
    and deadlock again in lockstep. Put it UNDER @router.* so FastAPI registers the
    wrapper; functools.wraps keeps the handler's signature for dependency injection.
    """
    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            delay = base_delay
            for attempt in range(1, attempts + 1):
                try:
                    return fn(*args, **kwargs)
                except Exception as e:
                    if not db_errors.is_deadlock(e):
                        raise
                    errno = e.args[0] if getattr(e, "args", None) else "?"
                    if attempt >= attempts:
                        _log.warning(
                            "%s still deadlocked (errno %s) after %d attempts; giving up",
                            fn.__name__, errno, attempts,
                        )
                        raise HTTPException(
                            status.HTTP_409_CONFLICT,
                            detail="The request hit a temporary lock conflict. Please try again.",
                        ) from e
                    _log.warning(
                        "%s deadlocked (errno %s); retry %d of %d",
                        fn.__name__, errno, attempt, attempts - 1,
                    )
                    time.sleep(min(delay, max_delay) + random.uniform(0, base_delay))
                    delay *= 2
        return wrapper
    return decorate
