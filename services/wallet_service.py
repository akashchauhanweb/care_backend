"""CARE Wallet subsystem (D-032).

Makes the "Wallet" payment method real: a stored per-passenger balance, an
immutable ledger, staff-initiated charges the passenger must approve from the
portal, and notifications.

Money flow for a wallet charge:
  1. Staff raise a charge against a group member's wallet  -> AK_PAYMENT_REQUEST (PENDING)
     + a notification to that passenger. The booking-desk gateway then polls.
  2. The passenger opens the portal, sees it, and APPROVES or DECLINES.
     On approve (all inside one locked transaction): the wallet is debited under
     SELECT ... FOR UPDATE (balance must cover it), a real group AK_PAYMENT row is
     written (method WALLET), a CHARGE ledger row is added, the request is marked
     APPROVED, and the raising staff member is notified.
  Refunds to a wallet are immediate (money handed back needs no approval): the
  wallet is credited + an AK_PAYMENT(REFUND, WALLET) row + a REFUND ledger row.

Wallets are created lazily (get-or-create) so the baseline stays at 0 rows.
Balance mutations always happen under a row lock (D-023 / D-030). Staff routes are
BOOKINGS_ONLY-gated; /me/* routes are PASSENGER-gated and strictly self-scoped.
"""
from decimal import Decimal

import pymysql
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from services.booking_service import _get_group_or_404, _money
from utilities import audit, db
from utilities.rbac import CurrentUser, require_passenger, require_permission

router = APIRouter(tags=["wallet"])
require_booking = require_permission("BOOKINGS_ONLY")


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
def _passenger_id(user: CurrentUser) -> int:
    """Resolve the logged-in PASSENGER account to its master passenger id."""
    row = db.query_one(
        "SELECT PASSENGER_ID FROM AK_PASSENGER_ACCOUNT WHERE ACCOUNT_ID = %s", (user.account_id,)
    )
    if not row:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="No passenger profile is linked to this account")
    return row["PASSENGER_ID"]


def _account_for_passenger(passenger_id: int) -> int | None:
    row = db.query_one(
        "SELECT ACCOUNT_ID FROM AK_PASSENGER_ACCOUNT WHERE PASSENGER_ID = %s", (passenger_id,)
    )
    return row["ACCOUNT_ID"] if row else None


def _passenger_or_404(passenger_id: int) -> dict:
    row = db.query_one(
        "SELECT PASSENGER_ID, FIRST_NAME, LAST_NAME FROM AK_PASSENGER WHERE PASSENGER_ID = %s",
        (passenger_id,),
    )
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Passenger not found")
    return row


def _assert_member(group_id: int, passenger_id: int) -> None:
    row = db.query_one(
        "SELECT 1 FROM AK_GROUP_MEMBER WHERE GROUP_ID = %s AND PASSENGER_ID = %s",
        (group_id, passenger_id),
    )
    if not row:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="That passenger is not a member of this group")


def _wallet_for_update(cur, passenger_id: int) -> dict:
    """Return the passenger's wallet row locked FOR UPDATE, creating it if absent."""
    cur.execute(
        "SELECT WALLET_ID, BALANCE_USD FROM AK_WALLET WHERE PASSENGER_ID = %s FOR UPDATE",
        (passenger_id,),
    )
    row = cur.fetchone()
    if row:
        return row
    cur.execute(
        "INSERT INTO AK_WALLET (PASSENGER_ID, BALANCE_USD, CREATED_AT, UPDATED_AT) VALUES (%s, 0.00, NOW(), NOW())",
        (passenger_id,),
    )
    return {"WALLET_ID": cur.lastrowid, "BALANCE_USD": Decimal("0.00")}


def _notify(cur, account_id: int | None, kind: str, title: str, body: str | None, request_id: int | None = None) -> None:
    if account_id is None:
        return  # passenger has no login; nothing to notify
    cur.execute(
        """
        INSERT INTO AK_NOTIFICATION (ACCOUNT_ID, KIND, TITLE, BODY, RELATED_REQUEST_ID, IS_READ, CREATED_AT)
        VALUES (%s, %s, %s, %s, %s, 'F', NOW())
        """,
        (account_id, kind, title, body, request_id),
    )


def _wallet_snapshot(passenger_id: int) -> dict:
    """Balance + ledger for a passenger (read-only; creates nothing)."""
    w = db.query_one(
        "SELECT WALLET_ID, BALANCE_USD, UPDATED_AT FROM AK_WALLET WHERE PASSENGER_ID = %s",
        (passenger_id,),
    )
    balance = _money(w["BALANCE_USD"]) if w else 0.0
    txns = []
    if w:
        txns = db.query(
            """
            SELECT TXN_ID, TXN_TYPE, AMOUNT_USD, BALANCE_AFTER_USD, RELATED_PAYMENT_ID, NOTE, CREATED_AT
            FROM AK_WALLET_TXN WHERE WALLET_ID = %s
            ORDER BY TXN_ID DESC
            """,
            (w["WALLET_ID"],),
        )
    return {
        "passenger_id": passenger_id,
        "balance_usd": balance,
        "transactions": [
            {
                "txn_id": t["TXN_ID"],
                "txn_type": t["TXN_TYPE"],
                "amount_usd": _money(t["AMOUNT_USD"]),
                "balance_after_usd": _money(t["BALANCE_AFTER_USD"]),
                "related_payment_id": t["RELATED_PAYMENT_ID"],
                "note": t["NOTE"],
                "created_at": t["CREATED_AT"],
            }
            for t in txns
        ],
    }


# --------------------------------------------------------------------------- #
# Pydantic bodies
# --------------------------------------------------------------------------- #
class TopUpIn(BaseModel):
    amount_usd: float = Field(gt=0)
    note: str | None = Field(default=None, max_length=200)


class WalletChargeIn(BaseModel):
    passenger_id: int
    amount_usd: float = Field(gt=0)


# =========================================================================== #
# Staff routes (BOOKINGS_ONLY)
# =========================================================================== #
@router.get("/wallets/{passenger_id}")
def get_wallet(passenger_id: int, _: CurrentUser = Depends(require_booking)):
    p = _passenger_or_404(passenger_id)
    snap = _wallet_snapshot(passenger_id)
    snap["passenger_name"] = f"{p['FIRST_NAME']} {p['LAST_NAME']}"
    return {"success": True, "data": snap}


@router.post("/wallets/{passenger_id}/topup", status_code=201)
@db.retry_on_deadlock()
def staff_topup(passenger_id: int, body: TopUpIn, staff: CurrentUser = Depends(require_booking)):
    """Staff add funds to a wallet (money handed over at the desk)."""
    _passenger_or_404(passenger_id)
    amount = Decimal(str(body.amount_usd))
    with db.transaction() as cur:
        w = _wallet_for_update(cur, passenger_id)
        new_balance = Decimal(w["BALANCE_USD"]) + amount
        cur.execute("UPDATE AK_WALLET SET BALANCE_USD = %s, UPDATED_AT = NOW() WHERE WALLET_ID = %s", (new_balance, w["WALLET_ID"]))
        cur.execute(
            """
            INSERT INTO AK_WALLET_TXN (WALLET_ID, TXN_TYPE, AMOUNT_USD, BALANCE_AFTER_USD, NOTE, CREATED_AT, CREATED_BY)
            VALUES (%s, 'TOPUP', %s, %s, %s, NOW(), %s)
            """,
            (w["WALLET_ID"], amount, new_balance, body.note or "Added at the desk", staff.account_id),
        )
        _notify(cur, _account_for_passenger(passenger_id), "WALLET_TOPUP",
                "Wallet topped up", f"${_money(amount):.2f} was added to your CARE Wallet.")
        audit.record("WALLET_TOPUP", actor=staff, target_type="WALLET", target_id=passenger_id,
                     details=f"${_money(amount):.2f} added at the desk", cur=cur)
    return {"success": True, "balance_usd": _money(new_balance)}


@router.post("/groups/{group_id}/wallet-charge", status_code=201)
@db.retry_on_deadlock()
def create_wallet_charge(group_id: int, body: WalletChargeIn, staff: CurrentUser = Depends(require_booking)):
    """Raise a wallet charge the passenger must approve in their portal."""
    _get_group_or_404(group_id)
    _assert_member(group_id, body.passenger_id)
    amount = Decimal(str(body.amount_usd))
    with db.transaction() as cur:
        cur.execute(
            """
            INSERT INTO AK_PAYMENT_REQUEST (GROUP_ID, PASSENGER_ID, AMOUNT_USD, PAYMENT_TYPE, STATUS, CREATED_AT, CREATED_BY)
            VALUES (%s, %s, %s, 'PAYMENT', 'PENDING', NOW(), %s)
            """,
            (group_id, body.passenger_id, amount, staff.account_id),
        )
        request_id = cur.lastrowid
        _notify(cur, _account_for_passenger(body.passenger_id), "PAYMENT_REQUEST",
                "Approve a wallet payment",
                f"CARE is requesting ${_money(amount):.2f} from your wallet. Open it to approve or decline.",
                request_id)
        audit.record("WALLET_CHARGE", actor=staff, target_type="GROUP", target_id=group_id,
                     details=f"requested ${_money(amount):.2f} from passenger {body.passenger_id}", cur=cur)
    return {"success": True, "request_id": request_id, "status": "PENDING"}


def net_collected(cur, group_id: int) -> Decimal:
    """What the group has actually paid in, net of prior refunds — the cap on any refund."""
    cur.execute(
        "SELECT PAYMENTS_TOTAL, REFUNDS_TOTAL FROM AK_V_GROUP_BALANCE WHERE GROUP_ID = %s",
        (group_id,),
    )
    b = cur.fetchone() or {}
    return Decimal(b.get("PAYMENTS_TOTAL") or 0) - Decimal(b.get("REFUNDS_TOTAL") or 0)


def apply_wallet_refund(cur, group_id: int, passenger_id: int, amount: Decimal,
                        actor: CurrentUser, note: str = "Refund to wallet") -> tuple[int, Decimal]:
    """Write a REFUND straight back to a passenger's wallet inside an open transaction:
    the REFUND payment row, the wallet credit, the ledger entry, a notification and the
    audit record. The caller must have validated `amount` (e.g. against net_collected).
    Returns (payment_id, new_balance). Shared by the staff/portal refund endpoints and by
    booking cancellation, so the money path is written in exactly one place."""
    w = _wallet_for_update(cur, passenger_id)
    new_balance = Decimal(w["BALANCE_USD"]) + amount
    audit.set_actor(actor, cur)  # whoever issues the refund (AK_PAYMENT audit trigger)
    cur.execute(
        "INSERT INTO AK_PAYMENT (GROUP_ID, PAYMENT_DATE, AMOUNT_USD, PAYMENT_METHOD, PAYMENT_TYPE) VALUES (%s, CURDATE(), %s, 'WALLET', 'REFUND')",
        (group_id, amount),
    )
    payment_id = cur.lastrowid
    cur.execute("UPDATE AK_WALLET SET BALANCE_USD = %s, UPDATED_AT = NOW() WHERE WALLET_ID = %s", (new_balance, w["WALLET_ID"]))
    cur.execute(
        """
        INSERT INTO AK_WALLET_TXN (WALLET_ID, TXN_TYPE, AMOUNT_USD, BALANCE_AFTER_USD, RELATED_PAYMENT_ID, NOTE, CREATED_AT, CREATED_BY)
        VALUES (%s, 'REFUND', %s, %s, %s, %s, NOW(), %s)
        """,
        (w["WALLET_ID"], amount, new_balance, payment_id, note, actor.account_id),
    )
    _notify(cur, _account_for_passenger(passenger_id), "WALLET_TOPUP",
            "Refund to your wallet", f"${_money(amount):.2f} was refunded to your CARE Wallet.")
    audit.record("WALLET_REFUND", actor=actor, target_type="GROUP", target_id=group_id,
                 details=f"${_money(amount):.2f} refunded to passenger {passenger_id}", cur=cur)
    return payment_id, new_balance


@router.post("/groups/{group_id}/wallet-refund", status_code=201)
@db.retry_on_deadlock()
def wallet_refund(group_id: int, body: WalletChargeIn, staff: CurrentUser = Depends(require_booking)):
    """Refund money straight back to a group member's wallet (no approval needed)."""
    _get_group_or_404(group_id)
    _assert_member(group_id, body.passenger_id)
    amount = Decimal(str(body.amount_usd))
    with db.transaction() as cur:
        # A refund can't hand back more than the group has actually paid in, net of prior refunds.
        collected = net_collected(cur, group_id)
        if amount > collected:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f"Refund ${_money(amount):.2f} is more than the ${_money(collected):.2f} collected from this group.",
            )
        payment_id, new_balance = apply_wallet_refund(cur, group_id, body.passenger_id, amount, staff)
    return {"success": True, "payment_id": payment_id, "balance_usd": _money(new_balance)}


@router.get("/payment-requests/{request_id}")
def get_payment_request(request_id: int, _: CurrentUser = Depends(require_booking)):
    """Staff poll a request's status (the gateway waits on this)."""
    row = db.query_one(
        """
        SELECT r.REQUEST_ID, r.GROUP_ID, r.PASSENGER_ID, r.AMOUNT_USD, r.PAYMENT_TYPE, r.STATUS,
               r.CREATED_AT, r.RESOLVED_AT, r.RESULT_PAYMENT_ID,
               p.FIRST_NAME, p.LAST_NAME
        FROM AK_PAYMENT_REQUEST r JOIN AK_PASSENGER p ON p.PASSENGER_ID = r.PASSENGER_ID
        WHERE r.REQUEST_ID = %s
        """,
        (request_id,),
    )
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Payment request not found")
    return {"success": True, "data": {
        "request_id": row["REQUEST_ID"], "group_id": row["GROUP_ID"],
        "passenger_id": row["PASSENGER_ID"], "passenger_name": f"{row['FIRST_NAME']} {row['LAST_NAME']}",
        "amount_usd": _money(row["AMOUNT_USD"]), "payment_type": row["PAYMENT_TYPE"],
        "status": row["STATUS"], "created_at": row["CREATED_AT"], "resolved_at": row["RESOLVED_AT"],
        "result_payment_id": row["RESULT_PAYMENT_ID"],
    }}


@router.post("/payment-requests/{request_id}/cancel")
@db.retry_on_deadlock()
def cancel_payment_request(request_id: int, staff: CurrentUser = Depends(require_booking)):
    """Staff withdraw a still-pending request."""
    with db.transaction() as cur:
        cur.execute("SELECT PASSENGER_ID, STATUS FROM AK_PAYMENT_REQUEST WHERE REQUEST_ID = %s FOR UPDATE", (request_id,))
        req = cur.fetchone()
        if not req:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Payment request not found")
        if req["STATUS"] != "PENDING":
            raise HTTPException(status.HTTP_409_CONFLICT, detail=f"Request is already {req['STATUS'].lower()}")
        cur.execute("UPDATE AK_PAYMENT_REQUEST SET STATUS = 'CANCELLED', RESOLVED_AT = NOW() WHERE REQUEST_ID = %s", (request_id,))
        _notify(cur, _account_for_passenger(req["PASSENGER_ID"]), "PAYMENT_DECLINED",
                "Wallet request withdrawn", "A pending wallet payment request was withdrawn by CARE.", request_id)
        audit.record("WALLET_REQUEST_CANCEL", actor=staff, target_type="REQUEST", target_id=request_id,
                     details=f"cancelled pending request for passenger {req['PASSENGER_ID']}", cur=cur)
    return {"success": True, "status": "CANCELLED"}


# =========================================================================== #
# Passenger self-service routes (PASSENGER, strictly self-scoped)
# =========================================================================== #
@router.get("/me/wallet")
def my_wallet(user: CurrentUser = Depends(require_passenger)):
    return {"success": True, "data": _wallet_snapshot(_passenger_id(user))}


@router.post("/me/wallet/topup", status_code=201)
@db.retry_on_deadlock()
def my_topup(body: TopUpIn, user: CurrentUser = Depends(require_passenger)):
    """Passenger self-top-up (funded through the fake card terminal; no card data stored)."""
    passenger_id = _passenger_id(user)
    amount = Decimal(str(body.amount_usd))
    with db.transaction() as cur:
        w = _wallet_for_update(cur, passenger_id)
        new_balance = Decimal(w["BALANCE_USD"]) + amount
        cur.execute("UPDATE AK_WALLET SET BALANCE_USD = %s, UPDATED_AT = NOW() WHERE WALLET_ID = %s", (new_balance, w["WALLET_ID"]))
        cur.execute(
            """
            INSERT INTO AK_WALLET_TXN (WALLET_ID, TXN_TYPE, AMOUNT_USD, BALANCE_AFTER_USD, NOTE, CREATED_AT)
            VALUES (%s, 'TOPUP', %s, %s, %s, NOW())
            """,
            (w["WALLET_ID"], amount, new_balance, body.note or "Added from card"),
        )
        audit.record("WALLET_TOPUP", actor=user, target_type="WALLET", target_id=passenger_id,
                     details=f"${_money(amount):.2f} self top-up", cur=cur)
    return {"success": True, "balance_usd": _money(new_balance)}


@router.get("/me/payment-requests")
def my_payment_requests(user: CurrentUser = Depends(require_passenger)):
    passenger_id = _passenger_id(user)
    rows = db.query(
        """
        SELECT r.REQUEST_ID, r.GROUP_ID, g.GROUP_NAME, r.AMOUNT_USD, r.PAYMENT_TYPE, r.STATUS,
               r.CREATED_AT, r.RESOLVED_AT
        FROM AK_PAYMENT_REQUEST r JOIN AK_GUEST_GROUP g ON g.GROUP_ID = r.GROUP_ID
        WHERE r.PASSENGER_ID = %s
        ORDER BY (r.STATUS = 'PENDING') DESC, r.REQUEST_ID DESC
        """,
        (passenger_id,),
    )
    return {"success": True, "data": [
        {
            "request_id": r["REQUEST_ID"], "group_id": r["GROUP_ID"], "group_name": r["GROUP_NAME"],
            "amount_usd": _money(r["AMOUNT_USD"]), "payment_type": r["PAYMENT_TYPE"],
            "status": r["STATUS"], "created_at": r["CREATED_AT"], "resolved_at": r["RESOLVED_AT"],
        }
        for r in rows
    ]}


def _load_request_for_passenger(cur, request_id: int, passenger_id: int) -> dict:
    cur.execute("SELECT * FROM AK_PAYMENT_REQUEST WHERE REQUEST_ID = %s FOR UPDATE", (request_id,))
    req = cur.fetchone()
    if not req:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Payment request not found")
    if req["PASSENGER_ID"] != passenger_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="This request is not yours")
    if req["STATUS"] != "PENDING":
        raise HTTPException(status.HTTP_409_CONFLICT, detail=f"Request is already {req['STATUS'].lower()}")
    return req


@router.post("/me/payment-requests/{request_id}/approve")
@db.retry_on_deadlock()
def approve_payment_request(request_id: int, user: CurrentUser = Depends(require_passenger)):
    passenger_id = _passenger_id(user)
    with db.transaction() as cur:
        req = _load_request_for_passenger(cur, request_id, passenger_id)
        amount = Decimal(req["AMOUNT_USD"])
        w = _wallet_for_update(cur, passenger_id)
        balance = Decimal(w["BALANCE_USD"])
        if balance < amount:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                detail=f"Wallet balance ${_money(balance):.2f} is short of ${_money(amount):.2f}. Top up first.")
        new_balance = balance - amount
        audit.set_actor(user, cur)  # the passenger approving (AK_PAYMENT audit trigger)
        cur.execute(
            "INSERT INTO AK_PAYMENT (GROUP_ID, PAYMENT_DATE, AMOUNT_USD, PAYMENT_METHOD, PAYMENT_TYPE) VALUES (%s, CURDATE(), %s, 'WALLET', 'PAYMENT')",
            (req["GROUP_ID"], amount),
        )
        payment_id = cur.lastrowid
        cur.execute("UPDATE AK_WALLET SET BALANCE_USD = %s, UPDATED_AT = NOW() WHERE WALLET_ID = %s", (new_balance, w["WALLET_ID"]))
        cur.execute(
            """
            INSERT INTO AK_WALLET_TXN (WALLET_ID, TXN_TYPE, AMOUNT_USD, BALANCE_AFTER_USD, RELATED_PAYMENT_ID, NOTE, CREATED_AT)
            VALUES (%s, 'CHARGE', %s, %s, %s, %s, NOW())
            """,
            (w["WALLET_ID"], amount, new_balance, payment_id, "Approved wallet payment"),
        )
        cur.execute(
            "UPDATE AK_PAYMENT_REQUEST SET STATUS = 'APPROVED', RESOLVED_AT = NOW(), RESULT_PAYMENT_ID = %s WHERE REQUEST_ID = %s",
            (payment_id, request_id),
        )
        _notify(cur, req["CREATED_BY"], "PAYMENT_APPROVED",
                "Wallet payment approved", f"A ${_money(amount):.2f} wallet payment was approved by the guest.", request_id)
        audit.record("WALLET_APPROVE", actor=user, target_type="GROUP", target_id=req["GROUP_ID"],
                     details=f"approved request {request_id}, ${_money(amount):.2f}", cur=cur)
    return {"success": True, "status": "APPROVED", "payment_id": payment_id, "balance_usd": _money(new_balance)}


@router.post("/me/payment-requests/{request_id}/decline")
@db.retry_on_deadlock()
def decline_payment_request(request_id: int, user: CurrentUser = Depends(require_passenger)):
    passenger_id = _passenger_id(user)
    with db.transaction() as cur:
        req = _load_request_for_passenger(cur, request_id, passenger_id)
        cur.execute("UPDATE AK_PAYMENT_REQUEST SET STATUS = 'DECLINED', RESOLVED_AT = NOW() WHERE REQUEST_ID = %s", (request_id,))
        _notify(cur, req["CREATED_BY"], "PAYMENT_DECLINED",
                "Wallet payment declined", f"A ${_money(Decimal(req['AMOUNT_USD'])):.2f} wallet payment was declined by the guest.", request_id)
        audit.record("WALLET_DECLINE", actor=user, target_type="GROUP", target_id=req["GROUP_ID"],
                     details=f"declined request {request_id}", cur=cur)
    return {"success": True, "status": "DECLINED"}


# --------------------------------------------------------------------------- #
# Notifications (recipient-scoped: the caller only ever sees their own)
# --------------------------------------------------------------------------- #
@router.get("/me/notifications")
def my_notifications(user: CurrentUser = Depends(require_passenger)):
    rows = db.query(
        """
        SELECT NOTIFICATION_ID, KIND, TITLE, BODY, RELATED_REQUEST_ID, IS_READ, CREATED_AT
        FROM AK_NOTIFICATION WHERE ACCOUNT_ID = %s
        ORDER BY NOTIFICATION_ID DESC LIMIT 50
        """,
        (user.account_id,),
    )
    unread = sum(1 for r in rows if r["IS_READ"] != "T")
    return {"success": True, "unread": unread, "data": [
        {
            "notification_id": r["NOTIFICATION_ID"], "kind": r["KIND"], "title": r["TITLE"],
            "body": r["BODY"], "related_request_id": r["RELATED_REQUEST_ID"],
            "is_read": r["IS_READ"] == "T", "created_at": r["CREATED_AT"],
        }
        for r in rows
    ]}


@router.post("/me/notifications/{notification_id}/read")
def mark_notification_read(notification_id: int, user: CurrentUser = Depends(require_passenger)):
    affected = db.execute(
        "UPDATE AK_NOTIFICATION SET IS_READ = 'T' WHERE NOTIFICATION_ID = %s AND ACCOUNT_ID = %s",
        (notification_id, user.account_id),
    )
    if not affected:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Notification not found")
    return {"success": True}


@router.post("/me/notifications/read-all")
def mark_all_read(user: CurrentUser = Depends(require_passenger)):
    db.execute("UPDATE AK_NOTIFICATION SET IS_READ = 'T' WHERE ACCOUNT_ID = %s AND IS_READ = 'F'", (user.account_id,))
    return {"success": True}
