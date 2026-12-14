"""Guest self-service booking — the write side (self-service booking, phase 2).

A signed-in passenger books a cabin for themselves and their party in one call,
without staff. This is a NEW passenger-scoped layer on top of the existing, tested
machinery — it composes the same AK_SP_BOOK_CABIN stored procedure (the §7 FOR
UPDATE cabin lock + bed-count/priced/membership rules) and the same payment tables
the booking desk uses. It never touches a staff endpoint, the booking core, or the
schema.

One POST /me/bookings does it all in a single transaction, so it is all-or-nothing:
  1. resolve each companion by the email the booker typed — an existing guest is
     reused (never a lookup of the whole passenger base), a new one is created with a
     login (MUST_CHANGE_PASSWORD='T', DOB temp password) and address/nationality
     inherited from the booker;
  2. check §7 one-group-per-trip for everyone;
  3. create the group (booker = lead) with a system-assigned unique slug name (B4);
  4. book the cabin + seat all occupants via AK_SP_BOOK_CABIN (the lock + §7 r2/r4/r7);
  5. take the pay-in-full amount (cabin base + per-pax surcharge x nights, the same
     formula as the §8 statement) by Card (AK_PAYMENT CREDIT) or CARE Wallet.
If any step fails — cabin taken, too many guests for the beds, wallet short — the
whole thing rolls back and nothing is left behind.
"""
import json
from datetime import date
from decimal import Decimal
from enum import Enum

import pymysql
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, model_validator

from services.booking_service import (
    EMAIL_PATTERN,
    PHONE_PATTERN,
    Gender,
    _age_on,
    _db_error_http,
    _money,
    _provision_passenger_account,
    _trip_nights,
    _trip_start_date,
)
from services.wallet_service import _wallet_for_update
from utilities import audit, db, security
from utilities.rbac import CurrentUser, require_passenger
from utilities.slug import group_base_slug, unique_slug

router = APIRouter(prefix="/me", tags=["self-booking"])


def _passenger_id(user: CurrentUser) -> int:
    row = db.query_one(
        "SELECT PASSENGER_ID FROM AK_PASSENGER_ACCOUNT WHERE ACCOUNT_ID = %s", (user.account_id,)
    )
    if not row:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="No passenger profile is linked to this account")
    return row["PASSENGER_ID"]


# --------------------------------------------------------------------------- #
# Companion lookup (the booker types an email; we never list the passenger base)
# --------------------------------------------------------------------------- #
@router.get("/booking/passenger-lookup")
def passenger_lookup(email: str = Query(..., min_length=3, max_length=120), user: CurrentUser = Depends(require_passenger)):
    """Resolve one typed email to a known guest, so the booker can confirm and skip
    re-typing. Returns only what's needed to recognise them (name + birth date); never
    an address, and only for the exact email given — there is no browse or search."""
    _passenger_id(user)  # must be a signed-in passenger
    row = db.query_one(
        "SELECT FIRST_NAME, LAST_NAME, DATE_OF_BIRTH FROM AK_PASSENGER WHERE EMAIL = %s",
        (email.strip(),),
    )
    if not row:
        return {"success": True, "found": False}
    return {"success": True, "found": True, "passenger": {
        "first_name": row["FIRST_NAME"], "last_name": row["LAST_NAME"], "date_of_birth": row["DATE_OF_BIRTH"],
    }}


@router.get("/booking/phone-check")
def phone_check(phone: str = Query(..., min_length=3, max_length=20), user: CurrentUser = Depends(require_passenger)):
    """Is this phone free for a brand-new companion? PHONE is UNIQUE on AK_PASSENGER, so a
    new guest can't reuse one — this lets the UI say so while the booker is still typing,
    instead of only at submit. Returns a boolean, never whose number it is."""
    _passenger_id(user)  # must be a signed-in passenger
    taken = db.query_one("SELECT 1 FROM AK_PASSENGER WHERE PHONE = %s", (phone.strip(),))
    return {"success": True, "available": taken is None}


# --------------------------------------------------------------------------- #
# Book
# --------------------------------------------------------------------------- #
class CompanionIn(BaseModel):
    """A fellow guest on the booking. Matched by email; the name/DOB/gender/phone are used
    only when the email is new (a brand-new companion). Address + nationality are inherited
    from the booker, so they aren't collected here."""
    email: str = Field(min_length=3, max_length=120, pattern=EMAIL_PATTERN)
    first_name: str | None = Field(default=None, max_length=60)
    last_name: str | None = Field(default=None, max_length=60)
    date_of_birth: date | None = None
    gender: Gender | None = None
    phone: str | None = Field(default=None, min_length=7, max_length=20, pattern=PHONE_PATTERN)


class PaymentChoice(str, Enum):
    CARD = "CARD"
    WALLET = "WALLET"


class ExtraSelectionIn(BaseModel):
    """An optional extra (a package or an activity) and which members of the party it is
    for. Guests are named by their index in the party: 0 is the booker (lead), 1 is the
    first companion, and so on — the same order as `companions`. This avoids re-resolving
    emails and is unambiguous against the occupants the booking just created."""

    guest_indexes: list[int] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_indexes(self) -> "ExtraSelectionIn":
        if len(set(self.guest_indexes)) != len(self.guest_indexes):
            raise ValueError("a guest appears more than once in guest_indexes")
        return self


class PackageSelectionIn(ExtraSelectionIn):
    package_id: int


class ReservationSelectionIn(ExtraSelectionIn):
    entertainment_id: int


class SelfBookingIn(BaseModel):
    trip_id: int
    stateroom_id: int
    companions: list[CompanionIn] = Field(default_factory=list)
    packages: list[PackageSelectionIn] = Field(default_factory=list)
    reservations: list[ReservationSelectionIn] = Field(default_factory=list)
    payment_method: PaymentChoice


@router.post("/bookings", status_code=201)
@db.retry_on_deadlock()
def create_self_booking(body: SelfBookingIn, user: CurrentUser = Depends(require_passenger)):
    lead_pid = _passenger_id(user)
    trip_id, stateroom_id = body.trip_id, body.stateroom_id

    # --- Cheap, read-only gate before we open the transaction (mirrors the booking desk). --- #
    ship = db.query_one(
        """
        SELECT sh.IS_LOCKED,
               (SELECT MIN(g.DEPARTURE_DATETIME) FROM AK_TRIP_SEGMENT g WHERE g.TRIP_ID = t.TRIP_ID) AS sdt
        FROM AK_TRIP t JOIN AK_SHIP sh ON sh.SHIP_ID = t.SHIP_ID WHERE t.TRIP_ID = %s
        """,
        (trip_id,),
    )
    if not ship or ship["IS_LOCKED"] != "T":
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Voyage not found")
    if not ship["sdt"] or ship["sdt"].date() < date.today():
        raise HTTPException(status.HTTP_409_CONFLICT, detail="This voyage has already sailed.")
    priced = db.query_one(
        "SELECT PRICE_PER_NIGHT_USD, EXTRA_PRICE_PER_PAX_NIGHT FROM AK_TRIP_STATEROOM WHERE TRIP_ID = %s AND STATEROOM_ID = %s",
        (trip_id, stateroom_id),
    )
    if not priced:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="That cabin isn't available on this voyage.")

    nights = _trip_nights(trip_id)
    ref = _trip_start_date(trip_id)
    price = Decimal(priced["PRICE_PER_NIGHT_USD"])
    extra = Decimal(priced["EXTRA_PRICE_PER_PAX_NIGHT"] or 0)

    try:
        with db.transaction() as cur:
            # Address + nationality a new companion inherits from the booker.
            cur.execute(
                "SELECT NATIONALITY, STREET_ADDRESS, CITY, STATE, COUNTRY, POSTAL_CODE, DATE_OF_BIRTH FROM AK_PASSENGER WHERE PASSENGER_ID = %s",
                (lead_pid,),
            )
            lead = cur.fetchone()
            if not lead:
                raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Your passenger profile is missing.")

            occupant_ids: list[int] = [lead_pid]
            occupant_dobs: list[date] = [lead["DATE_OF_BIRTH"]]

            # 1. Resolve companions by the typed email: reuse an existing guest, else create one.
            for comp in body.companions:
                email = comp.email.strip()
                cur.execute("SELECT PASSENGER_ID, DATE_OF_BIRTH FROM AK_PASSENGER WHERE EMAIL = %s", (email,))
                found = cur.fetchone()
                if found:
                    pid, dob = found["PASSENGER_ID"], found["DATE_OF_BIRTH"]
                    if pid == lead_pid:
                        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="You're already on this booking as the lead.")
                else:
                    if not (comp.first_name and comp.last_name and comp.date_of_birth and comp.gender and comp.phone):
                        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=f"New guest {email} needs a name, date of birth, gender and phone.")
                    cur.execute("SELECT PASSENGER_ID FROM AK_PASSENGER WHERE PHONE = %s", (comp.phone,))
                    if cur.fetchone():
                        raise HTTPException(status.HTTP_409_CONFLICT, detail=f"The phone for {email} is already registered to another guest.")
                    cur.execute(
                        """
                        INSERT INTO AK_PASSENGER
                            (FIRST_NAME, LAST_NAME, DATE_OF_BIRTH, GENDER, NATIONALITY, EMAIL, PHONE,
                             STREET_ADDRESS, CITY, STATE, COUNTRY, POSTAL_CODE)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (comp.first_name, comp.last_name, comp.date_of_birth, comp.gender.value,
                         lead["NATIONALITY"], email, comp.phone, lead["STREET_ADDRESS"], lead["CITY"],
                         lead["STATE"], lead["COUNTRY"], lead["POSTAL_CODE"]),
                    )
                    pid, dob = cur.lastrowid, comp.date_of_birth
                    # Give the new companion a login (they can self-set a password later). The
                    # AK_USER_ACCOUNT INSERT is audited; the booker is the creating actor.
                    audit.set_actor(user, cur)
                    _provision_passenger_account(cur, pid, email, comp.date_of_birth, created_by=user.account_id)

                if pid in occupant_ids:
                    raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="A guest is listed twice on this booking.")
                occupant_ids.append(pid)
                occupant_dobs.append(dob)

            # 2. §7 rule 1: nobody may already be in a group on this trip.
            for pid in occupant_ids:
                cur.execute(
                    """
                    SELECT 1 FROM AK_GROUP_MEMBER gm JOIN AK_GUEST_GROUP g ON g.GROUP_ID = gm.GROUP_ID
                    WHERE g.TRIP_ID = %s AND gm.PASSENGER_ID = %s AND g.STATUS <> 'CANCELLED'
                    """,
                    (trip_id, pid),
                )
                if cur.fetchone():
                    who = "You are" if pid == lead_pid else "One of your guests is"
                    raise HTTPException(status.HTTP_409_CONFLICT, detail=f"{who} already booked on this voyage in another group.")

            # 3. Create the group (booker = lead) with a unique system slug name (B4).
            cur.execute("SELECT TRIP_NAME FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,))
            trip_name = (cur.fetchone() or {}).get("TRIP_NAME", "")
            cur.execute("SELECT LAST_NAME FROM AK_PASSENGER WHERE PASSENGER_ID = %s", (lead_pid,))
            last_name = (cur.fetchone() or {}).get("LAST_NAME", "")
            base = group_base_slug(last_name, trip_name)
            cur.execute("SELECT GROUP_NAME FROM AK_GUEST_GROUP WHERE GROUP_NAME = %s OR GROUP_NAME LIKE %s", (base, base + "-%"))
            taken = {r["GROUP_NAME"] for r in cur.fetchall()}
            group_name = unique_slug(base, taken)
            cur.execute(
                "INSERT INTO AK_GUEST_GROUP (TRIP_ID, GROUP_NAME, GROUP_TYPE) VALUES (%s, %s, 'FAMILY')",
                (trip_id, group_name),
            )
            group_id = cur.lastrowid
            for pid in occupant_ids:
                cur.execute(
                    "INSERT INTO AK_GROUP_MEMBER (GROUP_ID, PASSENGER_ID, IS_LEAD) VALUES (%s, %s, %s)",
                    (group_id, pid, "T" if pid == lead_pid else "F"),
                )

            # 4. Book the cabin + seat everyone atomically (the §7 lock + bed/priced/membership rules).
            cur.callproc("AK_SP_BOOK_CABIN", (trip_id, stateroom_id, group_id, json.dumps(occupant_ids)))

            # 4b. Optional extras. Packages (AK_PASSENGER_PACKAGE) are per guest, whole-trip,
            # and billed now; activity reservations (AK_ENT_RESERVATION + _GUEST) are free to
            # reserve, any fee taken at check-in. A guest is named by party index (0 = lead),
            # mapped to the occupants just seated. Age gates mirror the booking desk: §7 r6 for
            # packages (MIN_AGE, else 5), each activity's own MIN_AGE. The UI blocks ineligible
            # picks; these checks are the backstop.
            n_occ = len(occupant_ids)
            packages_total = Decimal(0)
            for sel in body.packages:
                cur.execute(
                    "SELECT PACKAGE_NAME, MIN_AGE, PRICING_UNIT, PRICE_USD FROM AK_PACKAGE WHERE PACKAGE_ID = %s",
                    (sel.package_id,),
                )
                pkg = cur.fetchone()
                if not pkg:
                    raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="A selected package is no longer available.")
                min_age = pkg["MIN_AGE"] if pkg["MIN_AGE"] is not None else 5
                line = Decimal(pkg["PRICE_USD"]) * (nights if pkg["PRICING_UNIT"] == "PER_NIGHT" else 1)
                for i in sel.guest_indexes:
                    if i < 0 or i >= n_occ:
                        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="A package was selected for a guest who isn't on this booking.")
                    if _age_on(occupant_dobs[i], ref) < min_age:
                        raise HTTPException(
                            status.HTTP_400_BAD_REQUEST,
                            detail=f"A guest is under the minimum age ({min_age}) for the {pkg['PACKAGE_NAME']} package.",
                        )
                    cur.execute(
                        "INSERT INTO AK_PASSENGER_PACKAGE (PASSENGER_ID, TRIP_ID, PACKAGE_ID, PURCHASE_DATE) VALUES (%s, %s, %s, CURDATE())",
                        (occupant_ids[i], trip_id, sel.package_id),
                    )
                    packages_total += line

            for sel in body.reservations:
                cur.execute(
                    "SELECT ENTERTAINMENT_NAME, MIN_AGE FROM AK_ENTERTAINMENT WHERE ENTERTAINMENT_ID = %s",
                    (sel.entertainment_id,),
                )
                ent = cur.fetchone()
                if not ent:
                    raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="A selected activity is no longer available.")
                cur.execute(
                    "INSERT INTO AK_ENT_RESERVATION (GROUP_ID, ENTERTAINMENT_ID, RESERVATION_DATETIME) VALUES (%s, %s, NULL)",
                    (group_id, sel.entertainment_id),
                )
                res_id = cur.lastrowid
                for i in sel.guest_indexes:
                    if i < 0 or i >= n_occ:
                        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="An activity was reserved for a guest who isn't on this booking.")
                    if ent["MIN_AGE"] is not None and _age_on(occupant_dobs[i], ref) < ent["MIN_AGE"]:
                        raise HTTPException(
                            status.HTTP_400_BAD_REQUEST,
                            detail=f"A guest is under the minimum age ({ent['MIN_AGE']}) for {ent['ENTERTAINMENT_NAME']}.",
                        )
                    cur.execute(
                        "INSERT INTO AK_ENT_RESERVATION_GUEST (RESERVATION_ID, PASSENGER_ID) VALUES (%s, %s)",
                        (res_id, occupant_ids[i]),
                    )

            # 5. Pay in full — the §8 cabin formula plus any packages bought above.
            adults = sum(1 for d in occupant_dobs if _age_on(d, ref) >= 5)
            amount = price * nights + extra * adults * nights + packages_total
            audit.set_actor(user, cur)  # the guest paying (AK_PAYMENT audit trigger)
            if body.payment_method is PaymentChoice.WALLET:
                w = _wallet_for_update(cur, lead_pid)
                balance = Decimal(w["BALANCE_USD"])
                if balance < amount:
                    raise HTTPException(
                        status.HTTP_400_BAD_REQUEST,
                        detail=f"Your wallet balance {_money(balance):.2f} is short of {_money(amount):.2f}. Top up and try again.",
                    )
                cur.execute(
                    "INSERT INTO AK_PAYMENT (GROUP_ID, PAYMENT_DATE, AMOUNT_USD, PAYMENT_METHOD, PAYMENT_TYPE) VALUES (%s, CURDATE(), %s, 'WALLET', 'PAYMENT')",
                    (group_id, amount),
                )
                payment_id = cur.lastrowid
                new_balance = balance - amount
                cur.execute("UPDATE AK_WALLET SET BALANCE_USD = %s, UPDATED_AT = NOW() WHERE WALLET_ID = %s", (new_balance, w["WALLET_ID"]))
                cur.execute(
                    """
                    INSERT INTO AK_WALLET_TXN (WALLET_ID, TXN_TYPE, AMOUNT_USD, BALANCE_AFTER_USD, RELATED_PAYMENT_ID, NOTE, CREATED_AT)
                    VALUES (%s, 'CHARGE', %s, %s, %s, %s, NOW())
                    """,
                    (w["WALLET_ID"], amount, new_balance, payment_id, "Paid for a self-service booking"),
                )
            else:  # CARD — the fake terminal; no card data is stored
                cur.execute(
                    "INSERT INTO AK_PAYMENT (GROUP_ID, PAYMENT_DATE, AMOUNT_USD, PAYMENT_METHOD, PAYMENT_TYPE) VALUES (%s, CURDATE(), %s, 'CREDIT', 'PAYMENT')",
                    (group_id, amount),
                )
                payment_id = cur.lastrowid

            extras = []
            if body.packages:
                extras.append(f"{len(body.packages)} package(s)")
            if body.reservations:
                extras.append(f"{len(body.reservations)} reservation(s)")
            extras_note = f", {', '.join(extras)}" if extras else ""
            audit.record(
                "SELF_BOOKING", actor=user, target_type="GROUP", target_id=group_id,
                details=f"self-booked cabin {stateroom_id} on trip {trip_id}, {len(occupant_ids)} guest(s){extras_note}, paid {_money(amount):.2f} by {body.payment_method.value.lower()}",
                cur=cur,
            )
    except pymysql.err.IntegrityError as e:
        if e.args and e.args[0] == 1062:
            raise HTTPException(status.HTTP_409_CONFLICT, detail="That cabin was just booked by someone else. Please pick another.")
        raise _db_error_http(e)
    except pymysql.err.OperationalError as e:
        raise _db_error_http(e)

    return {
        "success": True,
        "group_id": group_id,
        "group_name": group_name,
        "trip_id": trip_id,
        "stateroom_id": stateroom_id,
        "guests": len(occupant_ids),
        "amount_paid_usd": _money(amount),
        "payment_id": payment_id,
        "payment_method": body.payment_method.value,
    }
