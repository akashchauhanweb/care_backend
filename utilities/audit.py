"""Audit trail helper (security hardening, bonus tier — D-044).

Two capture layers write to one append-only table, AK_AUDIT_LOG, tagged by SOURCE:

  * SOURCE='APP'     — written here from the request handler. Covers events that are
                       NOT a row change (a login success/failure) or that carry business
                       meaning a trigger can't name (the specific wallet operation). The
                       handler knows the authenticated actor from the JWT, so these rows
                       always have an actor.
  * SOURCE='TRIGGER' — written by AFTER INSERT/UPDATE/DELETE triggers on AK_PAYMENT and
                       AK_USER_ACCOUNT (see scripts/migrate_audit.py). These fire even if
                       a write bypasses the app, so they are the integrity trail. A trigger
                       cannot see the JWT, so it reads the actor from two session variables
                       the app sets on the same connection first — set_actor() below.

set_actor() must be called before any write to a triggered table (AK_PAYMENT /
AK_USER_ACCOUNT) so the trigger row records WHO. Our PyMySQL connection is cached per
thread and reused across requests (utilities/db.py, D-030), and @-variables are
connection-scoped, so each audited write sets the actor again just before its DML — a
later write never inherits a stale actor. A write on a path that forgot to set it still
logs the change, just with a NULL actor (the fail-safe, not the norm).

Both layers are atomic with the action: a trigger runs inside the same transaction as
its write, and an app-level record(cur=...) call inserts on the same cursor, so the audit
row and the action commit or roll back together.
"""
from utilities import db


def _actor_ids(actor, actor_id, actor_name):
    """Resolve (account_id, username) from a CurrentUser or explicit overrides."""
    aid = actor_id if actor_id is not None else (getattr(actor, "account_id", None) if actor else None)
    aname = actor_name if actor_name is not None else (getattr(actor, "username", None) if actor else None)
    return aid, aname


def set_actor(actor=None, cur=None, *, actor_id=None, actor_name=None) -> None:
    """Record the acting account on this connection so AK_AUDIT_LOG triggers capture it.

    Call it as the first statement of a transaction that writes to AK_PAYMENT or
    AK_USER_ACCOUNT. Pass the transaction's cursor as cur so the SET runs on that same
    connection; with no cur it runs as its own autocommit statement on this thread's
    connection (which the following db.execute reuses).
    """
    aid, aname = _actor_ids(actor, actor_id, actor_name)
    sql = "SET @ak_actor_id = %s, @ak_actor_name = %s"
    if cur is not None:
        cur.execute(sql, (aid, aname))
    else:
        db.execute(sql, (aid, aname))


def record(
    action: str,
    *,
    actor=None,
    actor_id=None,
    actor_name=None,
    target_type: str | None = None,
    target_id: int | None = None,
    details: str | None = None,
    cur=None,
) -> None:
    """Write one SOURCE='APP' audit row.

    Pass cur to write inside the caller's transaction (atomic with the action); with no
    cur it is a standalone autocommit insert (used by login, which has no transaction).
    details is free text for a human reader — never a secret, token or password.
    """
    aid, aname = _actor_ids(actor, actor_id, actor_name)
    sql = (
        "INSERT INTO AK_AUDIT_LOG "
        "(SOURCE, ACTION, ACTOR_ACCOUNT_ID, ACTOR_USERNAME, TARGET_TYPE, TARGET_ID, DETAILS) "
        "VALUES ('APP', %s, %s, %s, %s, %s, %s)"
    )
    params = (action, aid, aname, target_type, target_id, details)
    if cur is not None:
        cur.execute(sql, params)
    else:
        db.execute(sql, params)
