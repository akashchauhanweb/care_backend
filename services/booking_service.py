"""Booking desk (handoff §6C + §4): the staff-facing booking lifecycle.

Floor permission is BOOKINGS_ONLY (TRIPS_AND_BOOKINGS and ADMIN inherit it).
Built in sub-steps; this module currently covers:

  Sub-step 1 — Passengers & accounts
    - GET  /passengers            search the master directory (email / phone / name)
    - GET  /passengers/{id}       one passenger
    - POST /passengers            find-or-create by email OR phone (never duplicates),
                                  auto-provisioning a passenger login on first sight.

  Sub-step 2 — Guest groups (one group per passenger per trip, §7)
    - GET    /trips/{trip_id}/groups          groups on a trip
    - POST   /trips/{trip_id}/groups          create a group + initial members (one lead)
    - GET    /groups/{group_id}               group detail + members
    - DELETE /groups/{group_id}               delete an unused (empty) group
    - POST   /groups/{group_id}/cancel        cancel the booking (soft): release cabins,
                                              clear extras, keep the record, optional refund
    - POST   /groups/{group_id}/members       add a member (joins as non-lead)
    - DELETE /groups/{group_id}/members/{pid} remove a member
    - PUT    /groups/{group_id}/lead          reassign the single group lead

  Sub-step 3 — Cabin bookings & occupancy
    - GET    /trips/{trip_id}/bookings                       cabins booked on a trip
    - POST   /trips/{trip_id}/bookings                       book a priced cabin for a group
    - GET    /trips/{trip_id}/bookings/{sid}                 booking detail + occupants
    - DELETE /trips/{trip_id}/bookings/{sid}                 cancel a booking
    - POST   /trips/{trip_id}/bookings/{sid}/occupants       assign a group member to the cabin
    - DELETE /trips/{trip_id}/bookings/{sid}/occupants/{pid} unassign an occupant

  Sub-step 4 — Packages & entertainment
    - GET    /trips/{trip_id}/packages                      package purchases on a trip
    - POST   /trips/{trip_id}/packages                      sell a package to guests (age-gated)
    - DELETE /trips/{trip_id}/packages/{pid}/{package_id}   remove a purchase
    - GET    /groups/{group_id}/reservations                a group's entertainment reservations
    - POST   /groups/{group_id}/reservations               reserve an activity for group guests
    - GET    /reservations/{res_id}                         reservation detail + guests
    - DELETE /reservations/{res_id}                         cancel a reservation
    - POST   /reservations/{res_id}/guests                  add a guest to a reservation
    - DELETE /reservations/{res_id}/guests/{pid}            remove a guest

Packages (AK_PASSENGER_PACKAGE) are per passenger, whole-trip; the effective minimum
age is the package's MIN_AGE when set (e.g. 21 for the bar) else 5 (§7 r6). Entertainment
reservations (AK_ENT_RESERVATION + _GUEST) are group-level; included guests must be group
members and meet the activity's MIN_AGE when it has one. Fees are free here and may be
charged at check-in (sub-step 5). All ages are taken at the trip start date (D-025).

  Sub-step 5 — Payments & check-in / statement
    - GET    /groups/{group_id}/payments      payments recorded for a group
    - POST   /groups/{group_id}/payments      record a payment (group-level, many allowed)
    - DELETE /payments/{payment_id}           void a payment
    - GET    /groups/{group_id}/statement     derived itemized balance = charges - payments

Payments (AK_PAYMENT) are group-level, many per group, each AMOUNT_USD > 0 and a method
of CASH/CREDIT/DEBIT/WALLET. No real gateway is integrated; the backend only records the
payment and the UI mimics a gateway for the demo (D-026). The statement is the §8 group
balance, computed never-stored: cabin base x nights + per-pax surcharge x guests-5+ x
nights + package charges (PER_NIGHT x nights else once) + entertainment fees (catalog
FEE_USD x reserved guests) - payments. Because the Part-1 schema has no column for an
applied entertainment fee or a check-in flag, the fee is the catalog FEE_USD and the
statement doubles as the check-in sheet (D-026).

A group is scoped to exactly one trip (handoff §3). §7 rule 1 — a passenger may be
in only one group per trip — is enforced here across all of a trip's groups (the
AK_GROUP_MEMBER PK only stops the same passenger appearing twice in one group).
Each group keeps exactly one lead (IS_LEAD='T').

Booking a cabin requires the cabin to be priced for the trip (FK to AK_TRIP_STATEROOM),
which already guarantees the cabin is on the trip's ship (§7 r4, enforced at pricing).
The PK (TRIP_ID, STATEROOM_ID) stops double-booking. Occupancy enforces §7 r7 (the
occupant must be in the booking's group) and §7 r2 (guests aged 5+ in a cabin must not
exceed the cabin type's NUM_BEDS; children under 5 are free and uncounted). Ages are
taken at the trip's start date (embarkation), per §6/§8. Both "book a priced cabin" and
"assign an occupant" are read-modify-writes made correct under concurrency by a
pessimistic SELECT ... FOR UPDATE lock (checklist 1.7): booking locks the AK_TRIP_STATEROOM
row, occupancy locks the AK_STATEROOM_BOOKING row, so concurrent writers serialize; the
booking PK is the last-resort guard that makes double-booking impossible regardless.

A passenger login is the supertype/subtype pair AK_USER_ACCOUNT (ACCOUNT_TYPE
'PASSENGER') + AK_PASSENGER_ACCOUNT. USERNAME is the passenger's email; the initial
password is derived from the date of birth (DDMMYYYY) and MUST_CHANGE_PASSWORD='T'
forces a reset on first login (handoff §4). Email and phone are unique business keys
(AK_PASSENGER_EMAIL_UN / _PHONE_UN) so a returning guest is matched, not re-created.
"""
import json
from datetime import date, datetime
from decimal import Decimal
from enum import Enum

import pymysql
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, field_validator, model_validator

from utilities import audit, db, security
from utilities.db_errors import is_deadlock, signal_http
from utilities.rbac import CurrentUser, require_permission
from utilities.slug import group_base_slug, unique_slug

router = APIRouter(tags=["booking"])

# The booking desk floor; TRIPS_AND_BOOKINGS and ADMIN rank higher and pass too.
require_booking = require_permission("BOOKINGS_ONLY")

# Mirror of the AK_PASSENGER CHECK constraints, translated from POSIX to Python
# regex, so bad input is a clean 422 here instead of a DB error downstream.
EMAIL_PATTERN = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
PHONE_PATTERN = r"^\+?[0-9 ()\-]{7,20}$"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _get_or_404(sql: str, params: tuple, label: str) -> dict:
    row = db.query_one(sql, params)
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"{label} not found")
    return row


def _assert_passenger_exists(passenger_id: int) -> None:
    if not db.query_one("SELECT PASSENGER_ID FROM AK_PASSENGER WHERE PASSENGER_ID = %s", (passenger_id,)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Passenger {passenger_id} not found")


def _age_on(dob: date, ref: date) -> int:
    """Age in whole years that a person born on `dob` has on `ref`."""
    return ref.year - dob.year - ((ref.month, ref.day) < (dob.month, dob.day))


def _trip_start_date(trip_id: int) -> date:
    """The trip's embarkation date (earliest segment departure), derived from the
    itinerary (§8). Falls back to today if the trip has no segments yet."""
    row = db.query_one(
        "SELECT MIN(DEPARTURE_DATETIME) AS start_dt FROM AK_TRIP_SEGMENT WHERE TRIP_ID = %s",
        (trip_id,),
    )
    if row and row["start_dt"]:
        return row["start_dt"].date()
    return date.today()


def _assert_guest_on_trip(trip_id: int, passenger_id: int) -> None:
    """A passenger is a guest on a trip when they are a member of some group on it."""
    if not db.query_one(
        """
        SELECT 1 FROM AK_GROUP_MEMBER gm
        JOIN AK_GUEST_GROUP g ON g.GROUP_ID = gm.GROUP_ID
        WHERE g.TRIP_ID = %s AND gm.PASSENGER_ID = %s
        """,
        (trip_id, passenger_id),
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=f"Passenger {passenger_id} is not a guest on this trip (not in any group)",
        )


def _assert_one_group_per_trip(trip_id: int, passenger_id: int, exclude_group_id: int = 0) -> None:
    """§7 rule 1: a passenger may belong to only one group per trip. Raises 409 if
    the passenger is already in a *different* group on the same trip."""
    row = db.query_one(
        """
        SELECT gm.GROUP_ID
        FROM AK_GROUP_MEMBER gm
        JOIN AK_GUEST_GROUP g ON g.GROUP_ID = gm.GROUP_ID
        WHERE g.TRIP_ID = %s AND gm.PASSENGER_ID = %s AND gm.GROUP_ID <> %s
          AND g.STATUS <> 'CANCELLED'
        """,
        (trip_id, passenger_id, exclude_group_id),
    )
    if row:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"Passenger {passenger_id} is already in another group on this trip",
        )


def _db_error_http(e: Exception) -> HTTPException:
    """Map a MySQL error to a clean HTTP status."""
    if is_deadlock(e):
        # A transient lock abort is not a client error: let it bubble so a
        # @db.retry_on_deadlock handler can re-run the transaction. (Handlers that
        # catch OperationalError, e.g. book_cabin_with_occupants, route here first.)
        raise e
    sig = signal_http(e)  # a §7 trigger SIGNAL -> its carried 4xx + message
    if sig:
        return sig
    code = e.args[0] if getattr(e, "args", None) else None
    if code == 1062:  # ER_DUP_ENTRY
        return HTTPException(status.HTTP_409_CONFLICT, detail="Already exists (duplicate key)")
    if code == 1452:  # ER_NO_REFERENCED_ROW
        return HTTPException(status.HTTP_400_BAD_REQUEST, detail="References a record that does not exist")
    if code == 1451:  # ER_ROW_IS_REFERENCED
        return HTTPException(status.HTTP_409_CONFLICT, detail="Referenced by other records; cannot delete")
    if code == 3819:  # ER_CHECK_CONSTRAINT_VIOLATED
        return HTTPException(status.HTTP_400_BAD_REQUEST, detail="A field failed a database validation rule")
    return HTTPException(status.HTTP_409_CONFLICT, detail="Database integrity error")


def _provision_passenger_account(cur, passenger_id: int, email: str, dob: date, created_by: int) -> tuple[int, str]:
    """Create the AK_USER_ACCOUNT + AK_PASSENGER_ACCOUNT pair for a passenger.

    Returns (account_id, initial_password). The caller owns the transaction. The
    initial password is the DOB as DDMMYYYY; it is stored hashed and must be
    changed on first login (MUST_CHANGE_PASSWORD='T').
    """
    initial_password = dob.strftime("%d%m%Y")
    cur.execute(
        """
        INSERT INTO AK_USER_ACCOUNT
            (USERNAME, PASSWORD_HASH, IS_ACTIVE, MUST_CHANGE_PASSWORD, CREATED_DATE, CREATED_BY, ACCOUNT_TYPE)
        VALUES (%s, %s, 'T', 'T', NOW(), %s, 'PASSENGER')
        """,
        (email, security.hash_password(initial_password), created_by),
    )
    account_id = cur.lastrowid
    cur.execute(
        "INSERT INTO AK_PASSENGER_ACCOUNT (ACCOUNT_ID, PASSENGER_ID) VALUES (%s, %s)",
        (account_id, passenger_id),
    )
    return account_id, initial_password


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #
class Gender(str, Enum):
    MALE = "MALE"
    FEMALE = "FEMALE"
    OTHER = "OTHER"


class PassengerIn(BaseModel):
    first_name: str = Field(min_length=1, max_length=60)
    last_name: str = Field(min_length=1, max_length=60)
    date_of_birth: date
    gender: Gender
    nationality: str = Field(min_length=1, max_length=60)
    email: str = Field(min_length=3, max_length=120, pattern=EMAIL_PATTERN)
    phone: str = Field(min_length=7, max_length=20, pattern=PHONE_PATTERN)
    street_address: str = Field(min_length=1, max_length=150)
    city: str = Field(min_length=1, max_length=60)
    state: str | None = Field(default=None, max_length=60)
    country: str = Field(min_length=1, max_length=60)
    postal_code: str | None = Field(default=None, max_length=12)

    @field_validator("date_of_birth")
    @classmethod
    def _not_future(cls, v: date) -> date:
        if v > date.today():
            raise ValueError("date_of_birth cannot be in the future")
        return v


# =========================================================================== #
# Passengers
# =========================================================================== #
@router.get("/passengers")
def search_passengers(
    q: str | None = Query(default=None, description="Match on email, phone, first or last name"),
    _: CurrentUser = Depends(require_booking),
):
    if q:
        like = f"%{q}%"
        rows = db.query(
            """
            SELECT PASSENGER_ID, FIRST_NAME, LAST_NAME, DATE_OF_BIRTH, GENDER,
                   NATIONALITY, EMAIL, PHONE, CITY, COUNTRY
            FROM AK_PASSENGER
            WHERE EMAIL LIKE %s OR PHONE LIKE %s OR FIRST_NAME LIKE %s OR LAST_NAME LIKE %s
            ORDER BY LAST_NAME, FIRST_NAME
            LIMIT 100
            """,
            (like, like, like, like),
        )
    else:
        rows = db.query(
            """
            SELECT PASSENGER_ID, FIRST_NAME, LAST_NAME, DATE_OF_BIRTH, GENDER,
                   NATIONALITY, EMAIL, PHONE, CITY, COUNTRY
            FROM AK_PASSENGER
            ORDER BY LAST_NAME, FIRST_NAME
            LIMIT 100
            """
        )
    return {"success": True, "data": rows}


@router.get("/passengers/{passenger_id}")
def get_passenger(passenger_id: int, _: CurrentUser = Depends(require_booking)):
    row = db.query_one("SELECT * FROM AK_PASSENGER WHERE PASSENGER_ID = %s", (passenger_id,))
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Passenger not found")
    account = db.query_one(
        "SELECT ACCOUNT_ID FROM AK_PASSENGER_ACCOUNT WHERE PASSENGER_ID = %s", (passenger_id,)
    )
    row["account_id"] = account["ACCOUNT_ID"] if account else None
    return {"success": True, "data": row}


@router.put("/passengers/{passenger_id}")
def update_passenger(passenger_id: int, body: PassengerIn, _: CurrentUser = Depends(require_booking)):
    """Edit a passenger's master record. Email and phone stay unique business keys; a
    clash with another passenger is a 409. When the email changes and the passenger has
    a login, its USERNAME is kept in step (the login is keyed on email), all in one
    transaction."""
    existing = db.query_one(
        "SELECT EMAIL FROM AK_PASSENGER WHERE PASSENGER_ID = %s", (passenger_id,)
    )
    if not existing:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Passenger not found")
    email_changed = existing["EMAIL"] != body.email
    acct = db.query_one(
        "SELECT ACCOUNT_ID FROM AK_PASSENGER_ACCOUNT WHERE PASSENGER_ID = %s", (passenger_id,)
    )
    try:
        with db.transaction() as cur:
            cur.execute(
                """
                UPDATE AK_PASSENGER SET
                    FIRST_NAME = %s, LAST_NAME = %s, DATE_OF_BIRTH = %s, GENDER = %s,
                    NATIONALITY = %s, EMAIL = %s, PHONE = %s, STREET_ADDRESS = %s,
                    CITY = %s, STATE = %s, COUNTRY = %s, POSTAL_CODE = %s
                WHERE PASSENGER_ID = %s
                """,
                (body.first_name, body.last_name, body.date_of_birth, body.gender.value,
                 body.nationality, body.email, body.phone, body.street_address, body.city,
                 body.state, body.country, body.postal_code, passenger_id),
            )
            # The passenger login is keyed on the email (USERNAME); keep it in step.
            if email_changed and acct:
                cur.execute(
                    "UPDATE AK_USER_ACCOUNT SET USERNAME = %s WHERE ACCOUNT_ID = %s",
                    (body.email, acct["ACCOUNT_ID"]),
                )
    except (pymysql.err.IntegrityError, pymysql.err.OperationalError) as e:
        raise _db_error_http(e)
    return {"success": True, "passenger_id": passenger_id}


@router.post("/passengers")
def find_or_create_passenger(
    body: PassengerIn, response: Response, staff: CurrentUser = Depends(require_booking)
):
    """Find a passenger by email OR phone, else create one; provision a login on
    first sight. Returns 201 when a passenger is created, 200 when matched."""
    # Dedup: a returning guest matches on either unique business key.
    matches = db.query(
        "SELECT PASSENGER_ID FROM AK_PASSENGER WHERE EMAIL = %s OR PHONE = %s",
        (body.email, body.phone),
    )
    distinct_ids = {m["PASSENGER_ID"] for m in matches}

    if len(distinct_ids) > 1:
        # Email and phone belong to two different people — refuse to guess.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Email and phone match two different passengers; resolve before booking",
        )

    # ---- Reuse an existing passenger ---- #
    if distinct_ids:
        passenger_id = next(iter(distinct_ids))
        existing = db.query_one("SELECT * FROM AK_PASSENGER WHERE PASSENGER_ID = %s", (passenger_id,))
        acct = db.query_one(
            "SELECT ACCOUNT_ID FROM AK_PASSENGER_ACCOUNT WHERE PASSENGER_ID = %s", (passenger_id,)
        )
        if acct:
            account_block = {"account_id": acct["ACCOUNT_ID"], "username": existing["EMAIL"], "provisioned": False}
        else:
            # A master record with no login yet (e.g. seeded) — give it one now.
            try:
                with db.transaction() as cur:
                    account_id, initial_password = _provision_passenger_account(
                        cur, passenger_id, existing["EMAIL"], existing["DATE_OF_BIRTH"], staff.account_id
                    )
            except (pymysql.err.IntegrityError, pymysql.err.OperationalError) as e:
                raise _db_error_http(e)
            account_block = {
                "account_id": account_id,
                "username": existing["EMAIL"],
                "provisioned": True,
                "initial_password": initial_password,
            }
        return {"success": True, "passenger_id": passenger_id, "created": False, "account": account_block}

    # ---- Create a new passenger + its login, atomically ---- #
    try:
        with db.transaction() as cur:
            cur.execute(
                """
                INSERT INTO AK_PASSENGER
                    (FIRST_NAME, LAST_NAME, DATE_OF_BIRTH, GENDER, NATIONALITY, EMAIL, PHONE,
                     STREET_ADDRESS, CITY, STATE, COUNTRY, POSTAL_CODE)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (body.first_name, body.last_name, body.date_of_birth, body.gender.value,
                 body.nationality, body.email, body.phone, body.street_address, body.city,
                 body.state, body.country, body.postal_code),
            )
            passenger_id = cur.lastrowid
            account_id, initial_password = _provision_passenger_account(
                cur, passenger_id, body.email, body.date_of_birth, staff.account_id
            )
    except (pymysql.err.IntegrityError, pymysql.err.OperationalError) as e:
        raise _db_error_http(e)

    response.status_code = status.HTTP_201_CREATED
    return {
        "success": True,
        "passenger_id": passenger_id,
        "created": True,
        "account": {
            "account_id": account_id,
            "username": body.email,
            "provisioned": True,
            "initial_password": initial_password,
        },
    }


# =========================================================================== #
# Guest groups (AK_GUEST_GROUP + AK_GROUP_MEMBER)
# =========================================================================== #
def _get_group_or_404(group_id: int) -> dict:
    return _get_or_404(
        "SELECT GROUP_ID, TRIP_ID, GROUP_NAME, GROUP_TYPE, STATUS FROM AK_GUEST_GROUP WHERE GROUP_ID = %s",
        (group_id,),
        "Group",
    )


class GroupMemberIn(BaseModel):
    passenger_id: int
    is_lead: bool = False


class GroupIn(BaseModel):
    # group_name is system-assigned (B4): the server generates a globally-unique slug from the lead's
    # last name and the voyage. Any value sent here is ignored; the field stays optional for old clients.
    group_name: str | None = Field(default=None, max_length=100)
    group_type: str | None = Field(default=None, max_length=30)
    members: list[GroupMemberIn] = Field(min_length=1)

    @model_validator(mode="after")
    def _one_lead_no_dupes(self) -> "GroupIn":
        ids = [m.passenger_id for m in self.members]
        if len(set(ids)) != len(ids):
            raise ValueError("a passenger appears more than once in members")
        if sum(1 for m in self.members if m.is_lead) != 1:
            raise ValueError("exactly one member must be marked as the lead")
        return self


class AddMemberIn(BaseModel):
    passenger_id: int


class SetLeadIn(BaseModel):
    passenger_id: int


@router.get("/trips/{trip_id}/groups")
def list_groups(trip_id: int, _: CurrentUser = Depends(require_booking)):
    _get_or_404("SELECT TRIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    rows = db.query(
        """
        SELECT g.GROUP_ID, g.GROUP_NAME, g.GROUP_TYPE,
               (SELECT COUNT(*) FROM AK_GROUP_MEMBER m WHERE m.GROUP_ID = g.GROUP_ID) AS member_count,
               (SELECT CONCAT(p.FIRST_NAME, ' ', p.LAST_NAME)
                  FROM AK_GROUP_MEMBER m
                  JOIN AK_PASSENGER p ON p.PASSENGER_ID = m.PASSENGER_ID
                 WHERE m.GROUP_ID = g.GROUP_ID AND m.IS_LEAD = 'T' LIMIT 1) AS lead_name
        FROM AK_GUEST_GROUP g
        WHERE g.TRIP_ID = %s
        ORDER BY g.GROUP_NAME
        """,
        (trip_id,),
    )
    return {"success": True, "data": rows}


def _generate_group_name(trip_id: int, members: list[GroupMemberIn]) -> str:
    """Globally-unique slug `{leadLastName}-party-{voyage}` with a `-N` counter on collision (B4).
    Lead is the member flagged IS_LEAD, else the first member. The UNIQUE(GROUP_NAME) constraint is
    the final backstop; this picks a name that already clears it at generation time."""
    lead = next((m for m in members if m.is_lead), members[0] if members else None)
    last_name = ""
    if lead is not None:
        row = db.query_one("SELECT LAST_NAME FROM AK_PASSENGER WHERE PASSENGER_ID = %s", (lead.passenger_id,))
        last_name = row["LAST_NAME"] if row else ""
    trip = db.query_one("SELECT TRIP_NAME FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,))
    base = group_base_slug(last_name, trip["TRIP_NAME"] if trip else "")
    taken = {
        r["GROUP_NAME"]
        for r in db.query(
            "SELECT GROUP_NAME FROM AK_GUEST_GROUP WHERE GROUP_NAME = %s OR GROUP_NAME LIKE %s",
            (base, base + "-%"),
        )
    }
    return unique_slug(base, taken)


@router.post("/trips/{trip_id}/groups", status_code=201)
def create_group(trip_id: int, body: GroupIn, _: CurrentUser = Depends(require_booking)):
    _get_or_404("SELECT TRIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    # Each member must exist and not already be in another group on this trip (§7).
    for m in body.members:
        _assert_passenger_exists(m.passenger_id)
        _assert_one_group_per_trip(trip_id, m.passenger_id)

    # Retry on the rare race where two concurrent creates pick the same slug: the UNIQUE constraint
    # rejects the loser, we recompute (the winner's name is now in `taken`) and try again.
    last_err: Exception | None = None
    for _attempt in range(5):
        group_name = _generate_group_name(trip_id, body.members)
        try:
            with db.transaction() as cur:
                cur.execute(
                    "INSERT INTO AK_GUEST_GROUP (TRIP_ID, GROUP_NAME, GROUP_TYPE) VALUES (%s, %s, %s)",
                    (trip_id, group_name, body.group_type),
                )
                group_id = cur.lastrowid
                for m in body.members:
                    cur.execute(
                        "INSERT INTO AK_GROUP_MEMBER (GROUP_ID, PASSENGER_ID, IS_LEAD) VALUES (%s, %s, %s)",
                        (group_id, m.passenger_id, "T" if m.is_lead else "F"),
                    )
            return {"success": True, "group_id": group_id, "group_name": group_name}
        except pymysql.err.IntegrityError as e:
            if e.args and e.args[0] == 1062:  # duplicate GROUP_NAME lost the race — regenerate and retry
                last_err = e
                continue
            raise _db_error_http(e)
        except pymysql.err.OperationalError as e:
            raise _db_error_http(e)
    raise _db_error_http(last_err) if last_err else HTTPException(
        status.HTTP_409_CONFLICT, detail="Could not assign a unique group name; please try again."
    )


@router.get("/groups/{group_id}")
def get_group(group_id: int, _: CurrentUser = Depends(require_booking)):
    group = _get_or_404(
        """
        SELECT g.GROUP_ID, g.TRIP_ID, g.GROUP_NAME, g.GROUP_TYPE, t.TRIP_NAME
        FROM AK_GUEST_GROUP g
        JOIN AK_TRIP t ON t.TRIP_ID = g.TRIP_ID
        WHERE g.GROUP_ID = %s
        """,
        (group_id,),
        "Group",
    )
    members = db.query(
        """
        SELECT gm.PASSENGER_ID, p.FIRST_NAME, p.LAST_NAME, p.EMAIL, p.DATE_OF_BIRTH, gm.IS_LEAD
        FROM AK_GROUP_MEMBER gm
        JOIN AK_PASSENGER p ON p.PASSENGER_ID = gm.PASSENGER_ID
        WHERE gm.GROUP_ID = %s
        ORDER BY gm.IS_LEAD DESC, p.LAST_NAME, p.FIRST_NAME
        """,
        (group_id,),
    )
    group["members"] = members
    return {"success": True, "data": group}


@router.delete("/groups/{group_id}")
def delete_group(group_id: int, _: CurrentUser = Depends(require_booking)):
    _get_group_or_404(group_id)
    try:
        with db.transaction() as cur:
            cur.execute("DELETE FROM AK_GROUP_MEMBER WHERE GROUP_ID = %s", (group_id,))
            cur.execute("DELETE FROM AK_GUEST_GROUP WHERE GROUP_ID = %s", (group_id,))
    except (pymysql.err.IntegrityError, pymysql.err.OperationalError):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Group has bookings, packages, reservations or payments; cannot delete",
        )
    return {"success": True}


class CancelGroupIn(BaseModel):
    # Whether to refund collected money to a wallet, and how much / to whom. amount 0 = cancel
    # with no refund. refund_passenger_id is required when amount > 0 and must be a group member.
    refund_passenger_id: int | None = None
    refund_amount_usd: float = Field(default=0, ge=0)


def cancel_group_core(cur, group_id: int, actor: CurrentUser,
                      refund_passenger_id: int | None, refund_amount: Decimal) -> dict:
    """Cancel a booking inside an open transaction: flag the group CANCELLED, release its
    cabins (so they resell) and clear its packages + entertainment reservations, keeping the
    group, its members and its payments as the record; optionally refund collected money to a
    member's wallet. Shared by the staff and portal cancel endpoints. The caller has already
    applied any surface-specific gate (staff: none; portal: lead-only + the 72-hour cut-off).

    Deletes are child-first to respect the foreign keys; the group's AK_PAYMENT rows are never
    deleted, so the refund cap (net collected) and the audit trail stay intact."""
    cur.execute(
        "SELECT GROUP_ID, TRIP_ID, STATUS FROM AK_GUEST_GROUP WHERE GROUP_ID = %s FOR UPDATE",
        (group_id,),
    )
    group = cur.fetchone()
    if not group:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Group not found")
    if group["STATUS"] == "CANCELLED":
        raise HTTPException(status.HTTP_409_CONFLICT, detail="This booking is already cancelled")
    trip_id = group["TRIP_ID"]

    # 1) Optional refund (before the deletes; it reads AK_PAYMENT, which we never delete).
    payment_id = None
    if refund_amount > 0:
        if refund_passenger_id is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Choose a passenger to refund")
        if not cur.execute(
            "SELECT 1 FROM AK_GROUP_MEMBER WHERE GROUP_ID = %s AND PASSENGER_ID = %s",
            (group_id, refund_passenger_id),
        ):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="That passenger is not a member of this group")
        # Lazy import: wallet_service imports booking_service at module load, so importing it at
        # the top here would be a circular import.
        from services import wallet_service
        collected = wallet_service.net_collected(cur, group_id)
        if refund_amount > collected:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f"Refund ${_money(refund_amount):.2f} is more than the ${_money(collected):.2f} collected from this group.",
            )
        payment_id, _bal = wallet_service.apply_wallet_refund(
            cur, group_id, refund_passenger_id, refund_amount, actor, note="Booking cancellation refund"
        )

    # 2) Clear the group's entertainment reservations (guests first, then reservations).
    cur.execute(
        """
        DELETE rg FROM AK_ENT_RESERVATION_GUEST rg
        JOIN AK_ENT_RESERVATION r ON r.RESERVATION_ID = rg.RESERVATION_ID
        WHERE r.GROUP_ID = %s
        """,
        (group_id,),
    )
    cur.execute("DELETE FROM AK_ENT_RESERVATION WHERE GROUP_ID = %s", (group_id,))

    # 3) Clear the group members' packages on this trip (a member is in one group per trip).
    cur.execute(
        """
        DELETE pp FROM AK_PASSENGER_PACKAGE pp
        JOIN AK_GROUP_MEMBER gm ON gm.PASSENGER_ID = pp.PASSENGER_ID
        WHERE gm.GROUP_ID = %s AND pp.TRIP_ID = %s
        """,
        (group_id, trip_id),
    )

    # 4) Release the cabins: occupancy first (it FKs the booking), then the bookings.
    cur.execute(
        """
        DELETE o FROM AK_CABIN_OCCUPANCY o
        JOIN AK_STATEROOM_BOOKING b ON b.TRIP_ID = o.TRIP_ID AND b.STATEROOM_ID = o.STATEROOM_ID
        WHERE b.GROUP_ID = %s
        """,
        (group_id,),
    )
    cur.execute("DELETE FROM AK_STATEROOM_BOOKING WHERE GROUP_ID = %s", (group_id,))

    # 5) Flag the group cancelled (kept as the record).
    cur.execute(
        "UPDATE AK_GUEST_GROUP SET STATUS = 'CANCELLED', CANCELLED_AT = NOW(), CANCELLED_BY = %s WHERE GROUP_ID = %s",
        (actor.account_id, group_id),
    )
    detail = "cancelled booking"
    if payment_id is not None:
        detail += f", refunded ${_money(refund_amount):.2f} to passenger {refund_passenger_id}"
    audit.record("BOOKING_CANCEL", actor=actor, target_type="GROUP", target_id=group_id,
                 details=detail, cur=cur)
    return {"success": True, "status": "CANCELLED", "refund_payment_id": payment_id}


@router.post("/groups/{group_id}/cancel")
@db.retry_on_deadlock()
def cancel_group(group_id: int, body: CancelGroupIn, staff: CurrentUser = Depends(require_booking)):
    """Staff cancel a booking: release its cabins and clear its extras, keep the record, and
    optionally refund a full or partial amount to a chosen member's wallet. No date limit for
    staff (the 72-hour cut-off applies only to a guest cancelling their own booking)."""
    _get_group_or_404(group_id)
    with db.transaction() as cur:
        return cancel_group_core(
            cur, group_id, staff, body.refund_passenger_id, Decimal(str(body.refund_amount_usd))
        )


@router.post("/groups/{group_id}/members", status_code=201)
def add_member(group_id: int, body: AddMemberIn, _: CurrentUser = Depends(require_booking)):
    group = _get_group_or_404(group_id)
    _assert_passenger_exists(body.passenger_id)
    if db.query_one(
        "SELECT 1 FROM AK_GROUP_MEMBER WHERE GROUP_ID = %s AND PASSENGER_ID = %s",
        (group_id, body.passenger_id),
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Passenger is already in this group")
    _assert_one_group_per_trip(group["TRIP_ID"], body.passenger_id, exclude_group_id=group_id)
    # New members join as non-lead; use PUT /groups/{id}/lead to change the lead.
    db.execute(
        "INSERT INTO AK_GROUP_MEMBER (GROUP_ID, PASSENGER_ID, IS_LEAD) VALUES (%s, %s, 'F')",
        (group_id, body.passenger_id),
    )
    return {"success": True}


@router.delete("/groups/{group_id}/members/{passenger_id}")
def remove_member(group_id: int, passenger_id: int, _: CurrentUser = Depends(require_booking)):
    _get_group_or_404(group_id)
    member = db.query_one(
        "SELECT IS_LEAD FROM AK_GROUP_MEMBER WHERE GROUP_ID = %s AND PASSENGER_ID = %s",
        (group_id, passenger_id),
    )
    if not member:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Passenger is not a member of this group")
    total = db.query_one("SELECT COUNT(*) AS c FROM AK_GROUP_MEMBER WHERE GROUP_ID = %s", (group_id,))["c"]
    # Keep the one-lead invariant: don't strand a group with members but no lead.
    if member["IS_LEAD"] == "T" and total > 1:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Reassign the group lead before removing them (or delete the group)",
        )
    # §7 r7 would be violated if we removed someone still assigned to one of the
    # group's booked cabins — make them unassign the occupant first.
    if db.query_one(
        """
        SELECT 1
        FROM AK_CABIN_OCCUPANCY o
        JOIN AK_STATEROOM_BOOKING b ON b.TRIP_ID = o.TRIP_ID AND b.STATEROOM_ID = o.STATEROOM_ID
        WHERE b.GROUP_ID = %s AND o.PASSENGER_ID = %s
        """,
        (group_id, passenger_id),
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Passenger is a cabin occupant for this group; unassign them before removing",
        )
    try:
        db.execute(
            "DELETE FROM AK_GROUP_MEMBER WHERE GROUP_ID = %s AND PASSENGER_ID = %s",
            (group_id, passenger_id),
        )
    except (pymysql.err.IntegrityError, pymysql.err.OperationalError) as e:
        raise _db_error_http(e)
    return {"success": True}


@router.put("/groups/{group_id}/lead")
def set_lead(group_id: int, body: SetLeadIn, _: CurrentUser = Depends(require_booking)):
    _get_group_or_404(group_id)
    if not db.query_one(
        "SELECT 1 FROM AK_GROUP_MEMBER WHERE GROUP_ID = %s AND PASSENGER_ID = %s",
        (group_id, body.passenger_id),
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="That passenger is not a member of this group"
        )
    with db.transaction() as cur:
        cur.execute("UPDATE AK_GROUP_MEMBER SET IS_LEAD = 'F' WHERE GROUP_ID = %s", (group_id,))
        cur.execute(
            "UPDATE AK_GROUP_MEMBER SET IS_LEAD = 'T' WHERE GROUP_ID = %s AND PASSENGER_ID = %s",
            (group_id, body.passenger_id),
        )
    return {"success": True}


# =========================================================================== #
# Cabin bookings (AK_STATEROOM_BOOKING) + occupancy (AK_CABIN_OCCUPANCY)
# =========================================================================== #
class BookingIn(BaseModel):
    stateroom_id: int
    group_id: int


class OccupantIn(BaseModel):
    passenger_id: int


class BookingWithOccupantsIn(BaseModel):
    stateroom_id: int
    group_id: int
    occupants: list[int] = Field(default_factory=list)


def _get_booking_or_404(trip_id: int, stateroom_id: int) -> dict:
    return _get_or_404(
        """
        SELECT TRIP_ID, STATEROOM_ID, GROUP_ID, BOOKING_DATE
        FROM AK_STATEROOM_BOOKING WHERE TRIP_ID = %s AND STATEROOM_ID = %s
        """,
        (trip_id, stateroom_id),
        "Booking",
    )


@router.get("/trips/{trip_id}/bookings")
def list_bookings(trip_id: int, _: CurrentUser = Depends(require_booking)):
    _get_or_404("SELECT TRIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    rows = db.query(
        """
        SELECT b.STATEROOM_ID, r.CABIN_NUMBER, r.LOCATION, r.DECK_NUMBER,
               rt.TYPE_NAME, rt.NUM_BEDS, b.GROUP_ID, g.GROUP_NAME, b.BOOKING_DATE,
               (SELECT COUNT(*) FROM AK_CABIN_OCCUPANCY o
                 WHERE o.TRIP_ID = b.TRIP_ID AND o.STATEROOM_ID = b.STATEROOM_ID) AS occupant_count
        FROM AK_STATEROOM_BOOKING b
        JOIN AK_STATEROOM r ON r.STATEROOM_ID = b.STATEROOM_ID
        JOIN AK_STATEROOM_TYPE rt ON rt.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
        JOIN AK_GUEST_GROUP g ON g.GROUP_ID = b.GROUP_ID
        WHERE b.TRIP_ID = %s
        ORDER BY r.DECK_NUMBER, r.CABIN_NUMBER
        """,
        (trip_id,),
    )
    return {"success": True, "data": rows}


@router.post("/trips/{trip_id}/bookings", status_code=201)
@db.retry_on_deadlock()
def book_cabin(trip_id: int, body: BookingIn, _: CurrentUser = Depends(require_booking)):
    _get_or_404("SELECT TRIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    # The booking group must belong to this trip (static — check before locking).
    group = _get_group_or_404(body.group_id)
    if group["TRIP_ID"] != trip_id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="Group belongs to a different trip"
        )
    try:
        with db.transaction() as cur:
            # ⭑ Pessimistic lock (1.7): lock the priced trip-cabin row so two staff
            # booking the same cabin serialize here instead of racing the check below.
            # The second waiter resumes only after the first commits and then sees the
            # booking already exists. The PK is the last-resort guard; this makes the
            # read-modify-write correct under concurrency.
            cur.execute(
                "SELECT TRIP_ID FROM AK_TRIP_STATEROOM WHERE TRIP_ID = %s AND STATEROOM_ID = %s FOR UPDATE",
                (trip_id, body.stateroom_id),
            )
            if cur.fetchone() is None:
                # Cabin not offered/priced for this trip. Pricing already restricted
                # offered cabins to the trip's ship, so this also covers §7 r4.
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, detail="Cabin is not offered (priced) for this trip"
                )
            cur.execute(
                "SELECT 1 FROM AK_STATEROOM_BOOKING WHERE TRIP_ID = %s AND STATEROOM_ID = %s",
                (trip_id, body.stateroom_id),
            )
            if cur.fetchone() is not None:
                raise HTTPException(
                    status.HTTP_409_CONFLICT, detail="Cabin is already booked for this trip"
                )
            cur.execute(
                """
                INSERT INTO AK_STATEROOM_BOOKING (TRIP_ID, STATEROOM_ID, GROUP_ID, BOOKING_DATE)
                VALUES (%s, %s, %s, CURDATE())
                """,
                (trip_id, body.stateroom_id, body.group_id),
            )
    except pymysql.err.IntegrityError as e:
        if e.args and e.args[0] == 1062:
            raise HTTPException(status.HTTP_409_CONFLICT, detail="Cabin is already booked for this trip")
        raise _db_error_http(e)
    return {"success": True}


@router.post("/trips/{trip_id}/bookings/with-occupants", status_code=201)
@db.retry_on_deadlock()
def book_cabin_with_occupants(
    trip_id: int, body: BookingWithOccupantsIn, _: CurrentUser = Depends(require_booking)
):
    """Book a priced cabin AND seat its occupants in one atomic DB call (D-037).

    Delegates to the AK_SP_BOOK_CABIN stored procedure, which takes the same
    AK_TRIP_STATEROOM FOR UPDATE lock as book_cabin (1.7), verifies the §7 rules
    (r4 priced-for-trip, r7 group membership, r2 bed count) and inserts the
    booking plus every occupancy row in ONE transaction. Either the whole cabin
    lands or nothing does — unlike the former POST /bookings + N x POST
    .../occupants chain, which could half-complete on a mid-way failure. The
    procedure's SIGNALs carry the same 4xx + message as the two-step endpoints
    (mapped by _db_error_http -> signal_http). `occupants` may be empty to book a
    cabin with no occupants yet.
    """
    _get_or_404("SELECT TRIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    try:
        with db.transaction() as cur:
            cur.callproc(
                "AK_SP_BOOK_CABIN",
                (trip_id, body.stateroom_id, body.group_id, json.dumps(body.occupants)),
            )
    except (pymysql.err.OperationalError, pymysql.err.IntegrityError) as e:
        raise _db_error_http(e)
    return {"success": True}


@router.get("/trips/{trip_id}/bookings/{stateroom_id}")
def get_booking(trip_id: int, stateroom_id: int, _: CurrentUser = Depends(require_booking)):
    booking = _get_or_404(
        """
        SELECT b.TRIP_ID, b.STATEROOM_ID, b.GROUP_ID, b.BOOKING_DATE, g.GROUP_NAME,
               r.CABIN_NUMBER, r.LOCATION, r.DECK_NUMBER, rt.TYPE_NAME, rt.NUM_BEDS,
               ts.PRICE_PER_NIGHT_USD, ts.EXTRA_PRICE_PER_PAX_NIGHT
        FROM AK_STATEROOM_BOOKING b
        JOIN AK_GUEST_GROUP g ON g.GROUP_ID = b.GROUP_ID
        JOIN AK_STATEROOM r ON r.STATEROOM_ID = b.STATEROOM_ID
        JOIN AK_STATEROOM_TYPE rt ON rt.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
        JOIN AK_TRIP_STATEROOM ts ON ts.TRIP_ID = b.TRIP_ID AND ts.STATEROOM_ID = b.STATEROOM_ID
        WHERE b.TRIP_ID = %s AND b.STATEROOM_ID = %s
        """,
        (trip_id, stateroom_id),
        "Booking",
    )
    ref = _trip_start_date(trip_id)
    occupants = db.query(
        """
        SELECT o.PASSENGER_ID, p.FIRST_NAME, p.LAST_NAME, p.DATE_OF_BIRTH
        FROM AK_CABIN_OCCUPANCY o
        JOIN AK_PASSENGER p ON p.PASSENGER_ID = o.PASSENGER_ID
        WHERE o.TRIP_ID = %s AND o.STATEROOM_ID = %s
        ORDER BY p.LAST_NAME, p.FIRST_NAME
        """,
        (trip_id, stateroom_id),
    )
    for o in occupants:
        age = _age_on(o["DATE_OF_BIRTH"], ref)
        o["age_at_trip_start"] = age
        o["counts_against_beds"] = age >= 5
    booking["occupants"] = occupants
    booking["beds_used"] = sum(1 for o in occupants if o["counts_against_beds"])
    return {"success": True, "data": booking}


@router.delete("/trips/{trip_id}/bookings/{stateroom_id}")
def cancel_booking(trip_id: int, stateroom_id: int, _: CurrentUser = Depends(require_booking)):
    _get_booking_or_404(trip_id, stateroom_id)
    try:
        with db.transaction() as cur:
            cur.execute(
                "DELETE FROM AK_CABIN_OCCUPANCY WHERE TRIP_ID = %s AND STATEROOM_ID = %s",
                (trip_id, stateroom_id),
            )
            cur.execute(
                "DELETE FROM AK_STATEROOM_BOOKING WHERE TRIP_ID = %s AND STATEROOM_ID = %s",
                (trip_id, stateroom_id),
            )
    except (pymysql.err.IntegrityError, pymysql.err.OperationalError):
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail="Booking is referenced by other records; cannot cancel"
        )
    return {"success": True}


@router.post("/trips/{trip_id}/bookings/{stateroom_id}/occupants", status_code=201)
@db.retry_on_deadlock()
def assign_occupant(
    trip_id: int, stateroom_id: int, body: OccupantIn, _: CurrentUser = Depends(require_booking)
):
    booking = _get_booking_or_404(trip_id, stateroom_id)
    _assert_passenger_exists(body.passenger_id)
    # §7 r7: an occupant must be a member of the group that booked the cabin
    # (static — the booking's group never changes, so no lock needed here).
    if not db.query_one(
        "SELECT 1 FROM AK_GROUP_MEMBER WHERE GROUP_ID = %s AND PASSENGER_ID = %s",
        (booking["GROUP_ID"], body.passenger_id),
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Passenger is not a member of the group that booked this cabin",
        )
    # Age at trip start and the cabin's bed count are both static facts.
    ref = _trip_start_date(trip_id)
    dob = db.query_one("SELECT DATE_OF_BIRTH FROM AK_PASSENGER WHERE PASSENGER_ID = %s", (body.passenger_id,))["DATE_OF_BIRTH"]
    age = _age_on(dob, ref)
    num_beds = db.query_one(
        """
        SELECT rt.NUM_BEDS FROM AK_STATEROOM r
        JOIN AK_STATEROOM_TYPE rt ON rt.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
        WHERE r.STATEROOM_ID = %s
        """,
        (stateroom_id,),
    )["NUM_BEDS"]

    try:
        with db.transaction() as cur:
            # ⭑ Pessimistic lock (1.7): lock the booking row so all occupancy changes
            # for this cabin serialize. Without it, two staff could each read "1 of 2
            # beds used" and both insert, over-filling the cabin (§7 r2). The count and
            # the insert now happen under one lock.
            cur.execute(
                "SELECT GROUP_ID FROM AK_STATEROOM_BOOKING WHERE TRIP_ID = %s AND STATEROOM_ID = %s FOR UPDATE",
                (trip_id, stateroom_id),
            )
            if cur.fetchone() is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Booking not found")
            cur.execute(
                "SELECT 1 FROM AK_CABIN_OCCUPANCY WHERE TRIP_ID = %s AND STATEROOM_ID = %s AND PASSENGER_ID = %s",
                (trip_id, stateroom_id, body.passenger_id),
            )
            if cur.fetchone() is not None:
                raise HTTPException(status.HTTP_409_CONFLICT, detail="Passenger is already an occupant of this cabin")
            # §7 r2: guests aged 5+ must not exceed NUM_BEDS; children under 5 are free.
            if age >= 5:
                cur.execute(
                    """
                    SELECT p.DATE_OF_BIRTH FROM AK_CABIN_OCCUPANCY o
                    JOIN AK_PASSENGER p ON p.PASSENGER_ID = o.PASSENGER_ID
                    WHERE o.TRIP_ID = %s AND o.STATEROOM_ID = %s
                    """,
                    (trip_id, stateroom_id),
                )
                adults = sum(1 for r in cur.fetchall() if _age_on(r["DATE_OF_BIRTH"], ref) >= 5)
                if adults + 1 > num_beds:
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        detail=f"Cabin sleeps {num_beds} guest(s) aged 5+; adding this guest would exceed it",
                    )
            cur.execute(
                "INSERT INTO AK_CABIN_OCCUPANCY (TRIP_ID, STATEROOM_ID, PASSENGER_ID) VALUES (%s, %s, %s)",
                (trip_id, stateroom_id, body.passenger_id),
            )
    except pymysql.err.IntegrityError as e:
        if e.args and e.args[0] == 1062:
            raise HTTPException(status.HTTP_409_CONFLICT, detail="Passenger is already an occupant of this cabin")
        raise _db_error_http(e)
    return {"success": True, "age_at_trip_start": age, "counts_against_beds": age >= 5}


@router.delete("/trips/{trip_id}/bookings/{stateroom_id}/occupants/{passenger_id}")
def unassign_occupant(
    trip_id: int, stateroom_id: int, passenger_id: int, _: CurrentUser = Depends(require_booking)
):
    affected = db.execute(
        """
        DELETE FROM AK_CABIN_OCCUPANCY
        WHERE TRIP_ID = %s AND STATEROOM_ID = %s AND PASSENGER_ID = %s
        """,
        (trip_id, stateroom_id, passenger_id),
    )
    if affected == 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Occupant assignment not found")
    return {"success": True}


# =========================================================================== #
# Packages (AK_PASSENGER_PACKAGE)
# =========================================================================== #
class PackageSaleIn(BaseModel):
    package_id: int
    passenger_ids: list[int] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> "PackageSaleIn":
        if len(set(self.passenger_ids)) != len(self.passenger_ids):
            raise ValueError("a passenger appears more than once in passenger_ids")
        return self


@router.get("/trips/{trip_id}/packages")
def list_trip_packages(trip_id: int, _: CurrentUser = Depends(require_booking)):
    _get_or_404("SELECT TRIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    rows = db.query(
        """
        SELECT pp.PASSENGER_ID, p.FIRST_NAME, p.LAST_NAME, pp.PACKAGE_ID, pk.PACKAGE_NAME,
               pk.PACKAGE_CATEGORY, pk.PRICING_UNIT, pk.PRICE_USD, pp.PURCHASE_DATE
        FROM AK_PASSENGER_PACKAGE pp
        JOIN AK_PASSENGER p ON p.PASSENGER_ID = pp.PASSENGER_ID
        JOIN AK_PACKAGE pk ON pk.PACKAGE_ID = pp.PACKAGE_ID
        WHERE pp.TRIP_ID = %s
        ORDER BY p.LAST_NAME, p.FIRST_NAME, pk.PACKAGE_NAME
        """,
        (trip_id,),
    )
    return {"success": True, "data": rows}


@router.post("/trips/{trip_id}/packages", status_code=201)
def sell_package(trip_id: int, body: PackageSaleIn, _: CurrentUser = Depends(require_booking)):
    _get_or_404("SELECT TRIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    pkg = _get_or_404(
        "SELECT PACKAGE_ID, PACKAGE_NAME, MIN_AGE FROM AK_PACKAGE WHERE PACKAGE_ID = %s",
        (body.package_id,),
        "Package",
    )
    # §7 r6: packages require age >= 5 in general, or the package's MIN_AGE when set
    # (e.g. 21 for the bar/alcohol package). Evaluated at the trip start date.
    min_age = pkg["MIN_AGE"] if pkg["MIN_AGE"] is not None else 5
    ref = _trip_start_date(trip_id)
    for pid in body.passenger_ids:
        _assert_passenger_exists(pid)
        _assert_guest_on_trip(trip_id, pid)
        dob = db.query_one("SELECT DATE_OF_BIRTH FROM AK_PASSENGER WHERE PASSENGER_ID = %s", (pid,))["DATE_OF_BIRTH"]
        age = _age_on(dob, ref)
        if age < min_age:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f"Passenger {pid} is {age} at trip start; package '{pkg['PACKAGE_NAME']}' requires age {min_age}+",
            )

    # Whole-trip, all-or-nothing: insert every row in one transaction (dup -> 409).
    try:
        with db.transaction() as cur:
            for pid in body.passenger_ids:
                cur.execute(
                    """
                    INSERT INTO AK_PASSENGER_PACKAGE (PASSENGER_ID, TRIP_ID, PACKAGE_ID, PURCHASE_DATE)
                    VALUES (%s, %s, %s, CURDATE())
                    """,
                    (pid, trip_id, body.package_id),
                )
    except pymysql.err.IntegrityError as e:
        if e.args and e.args[0] == 1062:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail="One or more passengers already hold this package for this trip",
            )
        raise _db_error_http(e)
    return {"success": True, "sold": len(body.passenger_ids)}


@router.delete("/trips/{trip_id}/packages/{passenger_id}/{package_id}")
def remove_package(trip_id: int, passenger_id: int, package_id: int, _: CurrentUser = Depends(require_booking)):
    affected = db.execute(
        "DELETE FROM AK_PASSENGER_PACKAGE WHERE PASSENGER_ID = %s AND TRIP_ID = %s AND PACKAGE_ID = %s",
        (passenger_id, trip_id, package_id),
    )
    if affected == 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Package purchase not found")
    return {"success": True}


# =========================================================================== #
# Entertainment reservations (AK_ENT_RESERVATION + AK_ENT_RESERVATION_GUEST)
# =========================================================================== #
class ReservationIn(BaseModel):
    entertainment_id: int
    reservation_datetime: datetime | None = None
    passenger_ids: list[int] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> "ReservationIn":
        if len(set(self.passenger_ids)) != len(self.passenger_ids):
            raise ValueError("a passenger appears more than once in passenger_ids")
        return self


class ResGuestIn(BaseModel):
    passenger_id: int


def _get_reservation_or_404(res_id: int) -> dict:
    """Reservation joined to its group's trip and the activity's age limit."""
    return _get_or_404(
        """
        SELECT r.RESERVATION_ID, r.GROUP_ID, r.ENTERTAINMENT_ID, r.RESERVATION_DATETIME,
               g.TRIP_ID, e.ENTERTAINMENT_NAME, e.MIN_AGE
        FROM AK_ENT_RESERVATION r
        JOIN AK_GUEST_GROUP g ON g.GROUP_ID = r.GROUP_ID
        JOIN AK_ENTERTAINMENT e ON e.ENTERTAINMENT_ID = r.ENTERTAINMENT_ID
        WHERE r.RESERVATION_ID = %s
        """,
        (res_id,),
        "Reservation",
    )


def _assert_ent_age_ok(min_age, passenger_id: int, ref: date, activity: str) -> None:
    if min_age is None:
        return
    dob = db.query_one("SELECT DATE_OF_BIRTH FROM AK_PASSENGER WHERE PASSENGER_ID = %s", (passenger_id,))["DATE_OF_BIRTH"]
    age = _age_on(dob, ref)
    if age < min_age:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=f"Passenger {passenger_id} is {age} at trip start; '{activity}' requires age {min_age}+",
        )


@router.get("/groups/{group_id}/reservations")
def list_reservations(group_id: int, _: CurrentUser = Depends(require_booking)):
    _get_group_or_404(group_id)
    rows = db.query(
        """
        SELECT r.RESERVATION_ID, r.ENTERTAINMENT_ID, e.ENTERTAINMENT_NAME, e.FEE_USD, e.MIN_AGE,
               r.RESERVATION_DATETIME,
               (SELECT COUNT(*) FROM AK_ENT_RESERVATION_GUEST rg WHERE rg.RESERVATION_ID = r.RESERVATION_ID) AS guest_count
        FROM AK_ENT_RESERVATION r
        JOIN AK_ENTERTAINMENT e ON e.ENTERTAINMENT_ID = r.ENTERTAINMENT_ID
        WHERE r.GROUP_ID = %s
        ORDER BY e.ENTERTAINMENT_NAME, r.RESERVATION_ID
        """,
        (group_id,),
    )
    return {"success": True, "data": rows}


@router.post("/groups/{group_id}/reservations", status_code=201)
def create_reservation(group_id: int, body: ReservationIn, _: CurrentUser = Depends(require_booking)):
    group = _get_group_or_404(group_id)
    ent = _get_or_404(
        "SELECT ENTERTAINMENT_ID, ENTERTAINMENT_NAME, MIN_AGE FROM AK_ENTERTAINMENT WHERE ENTERTAINMENT_ID = %s",
        (body.entertainment_id,),
        "Entertainment",
    )
    ref = _trip_start_date(group["TRIP_ID"])
    # Guests must be members of this group; included guests must meet the age limit.
    for pid in body.passenger_ids:
        if not db.query_one(
            "SELECT 1 FROM AK_GROUP_MEMBER WHERE GROUP_ID = %s AND PASSENGER_ID = %s", (group_id, pid)
        ):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, detail=f"Passenger {pid} is not a member of this group"
            )
        _assert_ent_age_ok(ent["MIN_AGE"], pid, ref, ent["ENTERTAINMENT_NAME"])

    with db.transaction() as cur:
        cur.execute(
            "INSERT INTO AK_ENT_RESERVATION (GROUP_ID, ENTERTAINMENT_ID, RESERVATION_DATETIME) VALUES (%s, %s, %s)",
            (group_id, body.entertainment_id, body.reservation_datetime),
        )
        res_id = cur.lastrowid
        for pid in body.passenger_ids:
            cur.execute(
                "INSERT INTO AK_ENT_RESERVATION_GUEST (RESERVATION_ID, PASSENGER_ID) VALUES (%s, %s)",
                (res_id, pid),
            )
    return {"success": True, "reservation_id": res_id, "guests": len(body.passenger_ids)}


@router.get("/reservations/{res_id}")
def get_reservation(res_id: int, _: CurrentUser = Depends(require_booking)):
    res = _get_reservation_or_404(res_id)
    res["guests"] = db.query(
        """
        SELECT rg.PASSENGER_ID, p.FIRST_NAME, p.LAST_NAME, rg.CHECKED_IN_AT, rg.FEE_APPLIED_USD
        FROM AK_ENT_RESERVATION_GUEST rg
        JOIN AK_PASSENGER p ON p.PASSENGER_ID = rg.PASSENGER_ID
        WHERE rg.RESERVATION_ID = %s
        ORDER BY p.LAST_NAME, p.FIRST_NAME
        """,
        (res_id,),
    )
    return {"success": True, "data": res}


@router.delete("/reservations/{res_id}")
def delete_reservation(res_id: int, _: CurrentUser = Depends(require_booking)):
    _get_reservation_or_404(res_id)
    # A checked-in guest carries a FEE_APPLIED_USD that counts on the group statement; deleting
    # the reservation would drop that charge silently. Make staff undo the check-in first.
    if db.query_one(
        "SELECT 1 FROM AK_ENT_RESERVATION_GUEST WHERE RESERVATION_ID = %s AND CHECKED_IN_AT IS NOT NULL",
        (res_id,),
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="A guest on this reservation is checked in; undo the check-in before deleting it.",
        )
    with db.transaction() as cur:
        cur.execute("DELETE FROM AK_ENT_RESERVATION_GUEST WHERE RESERVATION_ID = %s", (res_id,))
        cur.execute("DELETE FROM AK_ENT_RESERVATION WHERE RESERVATION_ID = %s", (res_id,))
    return {"success": True}


@router.post("/reservations/{res_id}/guests", status_code=201)
def add_reservation_guest(res_id: int, body: ResGuestIn, _: CurrentUser = Depends(require_booking)):
    res = _get_reservation_or_404(res_id)
    if not db.query_one(
        "SELECT 1 FROM AK_GROUP_MEMBER WHERE GROUP_ID = %s AND PASSENGER_ID = %s",
        (res["GROUP_ID"], body.passenger_id),
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="Passenger is not a member of the reservation's group"
        )
    if db.query_one(
        "SELECT 1 FROM AK_ENT_RESERVATION_GUEST WHERE RESERVATION_ID = %s AND PASSENGER_ID = %s",
        (res_id, body.passenger_id),
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Passenger is already on this reservation")
    ref = _trip_start_date(res["TRIP_ID"])
    _assert_ent_age_ok(res["MIN_AGE"], body.passenger_id, ref, res["ENTERTAINMENT_NAME"])
    db.execute(
        "INSERT INTO AK_ENT_RESERVATION_GUEST (RESERVATION_ID, PASSENGER_ID) VALUES (%s, %s)",
        (res_id, body.passenger_id),
    )
    return {"success": True}


@router.delete("/reservations/{res_id}/guests/{passenger_id}")
def remove_reservation_guest(res_id: int, passenger_id: int, _: CurrentUser = Depends(require_booking)):
    affected = db.execute(
        "DELETE FROM AK_ENT_RESERVATION_GUEST WHERE RESERVATION_ID = %s AND PASSENGER_ID = %s",
        (res_id, passenger_id),
    )
    if affected == 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Reservation guest not found")
    return {"success": True}


# --- Check-in (AK_ENT_RESERVATION_GUEST.CHECKED_IN_AT / FEE_APPLIED_USD, D-029) --- #
class CheckInIn(BaseModel):
    # The fee actually charged; omit to apply the activity's catalog FEE_USD.
    fee_applied_usd: float | None = Field(default=None, ge=0)


@router.post("/reservations/{res_id}/guests/{passenger_id}/check-in")
def check_in_guest(res_id: int, passenger_id: int, body: CheckInIn, _: CurrentUser = Depends(require_booking)):
    """Check a reserved guest in: stamp the server time and the fee charged. The fee
    defaults to the activity's catalog FEE_USD and may be overridden by staff (crowd
    control). Idempotent re-check-in just refreshes the stamp."""
    res = _get_reservation_or_404(res_id)
    guest = db.query_one(
        "SELECT CHECKED_IN_AT FROM AK_ENT_RESERVATION_GUEST WHERE RESERVATION_ID = %s AND PASSENGER_ID = %s",
        (res_id, passenger_id),
    )
    if not guest:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Passenger is not on this reservation")
    if body.fee_applied_usd is not None:
        fee = body.fee_applied_usd
    else:
        ent = db.query_one(
            "SELECT FEE_USD FROM AK_ENTERTAINMENT WHERE ENTERTAINMENT_ID = %s", (res["ENTERTAINMENT_ID"],)
        )
        fee = float(ent["FEE_USD"]) if ent else 0.0
    db.execute(
        """
        UPDATE AK_ENT_RESERVATION_GUEST SET CHECKED_IN_AT = NOW(), FEE_APPLIED_USD = %s
        WHERE RESERVATION_ID = %s AND PASSENGER_ID = %s
        """,
        (fee, res_id, passenger_id),
    )
    return {"success": True, "fee_applied_usd": _money(fee)}


@router.delete("/reservations/{res_id}/guests/{passenger_id}/check-in")
def undo_check_in(res_id: int, passenger_id: int, _: CurrentUser = Depends(require_booking)):
    """Undo a check-in: clear the stamp and the applied fee (back to not-checked-in)."""
    # Existence check first: an already-not-checked-in guest changes 0 rows, which must
    # not be mistaken for a missing guest.
    if not db.query_one(
        "SELECT 1 FROM AK_ENT_RESERVATION_GUEST WHERE RESERVATION_ID = %s AND PASSENGER_ID = %s",
        (res_id, passenger_id),
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Passenger is not on this reservation")
    db.execute(
        """
        UPDATE AK_ENT_RESERVATION_GUEST SET CHECKED_IN_AT = NULL, FEE_APPLIED_USD = NULL
        WHERE RESERVATION_ID = %s AND PASSENGER_ID = %s
        """,
        (res_id, passenger_id),
    )
    return {"success": True}


# =========================================================================== #
# Payments (AK_PAYMENT) + derived group statement / balance (§8)
# =========================================================================== #
class PaymentMethod(str, Enum):
    CASH = "CASH"
    CREDIT = "CREDIT"
    DEBIT = "DEBIT"
    WALLET = "WALLET"


class PaymentType(str, Enum):
    PAYMENT = "PAYMENT"
    REFUND = "REFUND"


class PaymentIn(BaseModel):
    amount_usd: float = Field(gt=0)  # always positive; the type says which direction
    payment_method: PaymentMethod
    payment_type: PaymentType = PaymentType.PAYMENT
    payment_date: date | None = None  # defaults to today when omitted


def _money(x) -> float:
    """Round a monetary quantity to cents for the response."""
    return float(Decimal(x).quantize(Decimal("0.01")))


def _trip_nights(trip_id: int) -> int:
    """Calendar nights aboard = final arrival date - embarkation date (§8)."""
    row = db.query_one(
        """
        SELECT MIN(DEPARTURE_DATETIME) AS s, MAX(ARRIVAL_DATETIME) AS e
        FROM AK_TRIP_SEGMENT WHERE TRIP_ID = %s
        """,
        (trip_id,),
    )
    if row and row["s"] and row["e"]:
        return (row["e"].date() - row["s"].date()).days
    return 0


@router.get("/groups/{group_id}/payments")
def list_payments(group_id: int, _: CurrentUser = Depends(require_booking)):
    _get_group_or_404(group_id)
    rows = db.query(
        """
        SELECT PAYMENT_ID, PAYMENT_DATE, AMOUNT_USD, PAYMENT_METHOD, PAYMENT_TYPE
        FROM AK_PAYMENT WHERE GROUP_ID = %s
        ORDER BY PAYMENT_DATE, PAYMENT_ID
        """,
        (group_id,),
    )
    return {"success": True, "data": rows}


@router.post("/groups/{group_id}/payments", status_code=201)
@db.retry_on_deadlock()
def record_payment(group_id: int, body: PaymentIn, staff: CurrentUser = Depends(require_booking)):
    # A WALLET payment moves real money in a passenger's wallet, so it is only ever created
    # by the wallet flow (staff raise a charge -> the guest approves it in their portal, which
    # debits the wallet and writes the AK_PAYMENT + ledger rows together). Recording one here
    # would book the payment with no matching wallet movement, so it is refused.
    if body.payment_method is PaymentMethod.WALLET:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Wallet payments are approved by the guest from their portal; raise a wallet charge instead.",
        )
    amount = Decimal(str(body.amount_usd))
    with db.transaction() as cur:
        # Lock the group so the balance can't be raced by a concurrent payment/refund: the cap
        # below reads the §8 balance view and the insert both happen under this one lock.
        cur.execute("SELECT GROUP_ID FROM AK_GUEST_GROUP WHERE GROUP_ID = %s FOR UPDATE", (group_id,))
        if cur.fetchone() is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Group not found")
        cur.execute(
            "SELECT PAYMENTS_TOTAL, REFUNDS_TOTAL, BALANCE_DUE FROM AK_V_GROUP_BALANCE WHERE GROUP_ID = %s",
            (group_id,),
        )
        bal = cur.fetchone() or {}
        balance_due = Decimal(bal.get("BALANCE_DUE") or 0)
        net_collected = Decimal(bal.get("PAYMENTS_TOTAL") or 0) - Decimal(bal.get("REFUNDS_TOTAL") or 0)
        if body.payment_type is PaymentType.REFUND:
            # A refund can't hand back more than the group has actually paid in (net of prior refunds).
            if amount > net_collected:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    detail=f"Refund ${_money(amount):.2f} is more than the ${_money(net_collected):.2f} collected from this group.",
                )
        else:
            # A payment can't exceed what is still owed.
            if balance_due <= 0:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    detail="This group's balance is already settled; no further payment is due.",
                )
            if amount > balance_due:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    detail=f"Payment ${_money(amount):.2f} is more than the ${_money(balance_due):.2f} balance due.",
                )
        audit.set_actor(staff, cur)  # the staff member recording this payment (AK_PAYMENT audit trigger)
        cur.execute(
            """
            INSERT INTO AK_PAYMENT (GROUP_ID, PAYMENT_DATE, AMOUNT_USD, PAYMENT_METHOD, PAYMENT_TYPE)
            VALUES (%s, COALESCE(%s, CURDATE()), %s, %s, %s)
            """,
            (group_id, body.payment_date, body.amount_usd, body.payment_method.value, body.payment_type.value),
        )
        payment_id = cur.lastrowid
    return {"success": True, "payment_id": payment_id}


@router.delete("/payments/{payment_id}")
@db.retry_on_deadlock()
def void_payment(payment_id: int, staff: CurrentUser = Depends(require_booking)):
    # A wallet payment moved real money in the passenger's wallet, so voiding it must
    # reverse that first (D-032) — otherwise the group's balance goes back up while the
    # wallet money stays gone. Everything happens in one transaction; the FKs to
    # AK_PAYMENT are ON DELETE SET NULL so the ledger survives the delete.
    with db.transaction() as cur:
        audit.set_actor(staff, cur)  # the staff member voiding this payment (AK_PAYMENT delete trigger)
        cur.execute(
            "SELECT PAYMENT_ID, PAYMENT_METHOD, AMOUNT_USD FROM AK_PAYMENT WHERE PAYMENT_ID = %s FOR UPDATE",
            (payment_id,),
        )
        pay = cur.fetchone()
        if not pay:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Payment not found")

        if pay["PAYMENT_METHOD"] == "WALLET":
            cur.execute(
                "SELECT TXN_ID, WALLET_ID, TXN_TYPE, AMOUNT_USD FROM AK_WALLET_TXN WHERE RELATED_PAYMENT_ID = %s",
                (payment_id,),
            )
            txn = cur.fetchone()
            if txn:
                cur.execute("SELECT BALANCE_USD FROM AK_WALLET WHERE WALLET_ID = %s FOR UPDATE", (txn["WALLET_ID"],))
                balance = Decimal(cur.fetchone()["BALANCE_USD"])
                amt = Decimal(txn["AMOUNT_USD"])
                if txn["TXN_TYPE"] == "CHARGE":
                    # Money had left the wallet to pay; give it back.
                    new_balance, rev_type, note = balance + amt, "REFUND", "Reversed a voided wallet payment"
                else:  # a wallet REFUND being voided — take the credited money back out
                    if balance < amt:
                        raise HTTPException(
                            status.HTTP_409_CONFLICT,
                            detail="Cannot void: that refund has already been spent from the wallet",
                        )
                    new_balance, rev_type, note = balance - amt, "CHARGE", "Reversed a voided wallet refund"
                cur.execute("UPDATE AK_WALLET SET BALANCE_USD = %s, UPDATED_AT = NOW() WHERE WALLET_ID = %s", (new_balance, txn["WALLET_ID"]))
                cur.execute(
                    """
                    INSERT INTO AK_WALLET_TXN (WALLET_ID, TXN_TYPE, AMOUNT_USD, BALANCE_AFTER_USD, NOTE, CREATED_AT)
                    VALUES (%s, %s, %s, %s, %s, NOW())
                    """,
                    (txn["WALLET_ID"], rev_type, amt, new_balance, note),
                )

        cur.execute("DELETE FROM AK_PAYMENT WHERE PAYMENT_ID = %s", (payment_id,))
    return {"success": True}


def compute_group_statement(group_id: int) -> dict | None:
    """Build the group's itemized §8 account (charges minus payments), computed on the
    fly. Returns the data block, or None if the group does not exist. Shared by the
    booking-desk statement route and the passenger portal."""
    group = db.query_one(
        """
        SELECT g.GROUP_ID, g.GROUP_NAME, g.TRIP_ID, t.TRIP_NAME
        FROM AK_GUEST_GROUP g JOIN AK_TRIP t ON t.TRIP_ID = g.TRIP_ID
        WHERE g.GROUP_ID = %s
        """,
        (group_id,),
    )
    if group is None:
        return None
    trip_id = group["TRIP_ID"]
    nights = _trip_nights(trip_id)
    ref = _trip_start_date(trip_id)

    # --- Cabins: base x nights + per-pax (5+) surcharge x nights --- #
    # The group-level totals come from the AK_V_GROUP_BALANCE view (below); the loops here
    # build only the itemized lines the statement shows.
    cabin_items: list[dict] = []
    booked = db.query(
        """
        SELECT b.STATEROOM_ID, r.CABIN_NUMBER, ts.PRICE_PER_NIGHT_USD, ts.EXTRA_PRICE_PER_PAX_NIGHT
        FROM AK_STATEROOM_BOOKING b
        JOIN AK_TRIP_STATEROOM ts ON ts.TRIP_ID = b.TRIP_ID AND ts.STATEROOM_ID = b.STATEROOM_ID
        JOIN AK_STATEROOM r ON r.STATEROOM_ID = b.STATEROOM_ID
        WHERE b.TRIP_ID = %s AND b.GROUP_ID = %s
        ORDER BY r.CABIN_NUMBER
        """,
        (trip_id, group_id),
    )
    for c in booked:
        occ = db.query(
            """
            SELECT p.DATE_OF_BIRTH FROM AK_CABIN_OCCUPANCY o
            JOIN AK_PASSENGER p ON p.PASSENGER_ID = o.PASSENGER_ID
            WHERE o.TRIP_ID = %s AND o.STATEROOM_ID = %s
            """,
            (trip_id, c["STATEROOM_ID"]),
        )
        adults = sum(1 for o in occ if _age_on(o["DATE_OF_BIRTH"], ref) >= 5)
        base = c["PRICE_PER_NIGHT_USD"] * nights
        extra = c["EXTRA_PRICE_PER_PAX_NIGHT"] or Decimal("0")
        surcharge = extra * adults * nights
        subtotal = base + surcharge
        cabin_items.append({
            "stateroom_id": c["STATEROOM_ID"],
            "cabin_number": c["CABIN_NUMBER"],
            "price_per_night_usd": _money(c["PRICE_PER_NIGHT_USD"]),
            "nights": nights,
            "base": _money(base),
            "guests_5plus": adults,
            "extra_per_pax_night": _money(extra),
            "surcharge": _money(surcharge),
            "subtotal": _money(subtotal),
        })

    # --- Packages held by this group's members on this trip --- #
    package_items: list[dict] = []
    pkgs = db.query(
        """
        SELECT pp.PASSENGER_ID, p.FIRST_NAME, p.LAST_NAME, pk.PACKAGE_NAME,
               pk.PRICING_UNIT, pk.PRICE_USD
        FROM AK_PASSENGER_PACKAGE pp
        JOIN AK_GROUP_MEMBER gm ON gm.PASSENGER_ID = pp.PASSENGER_ID AND gm.GROUP_ID = %s
        JOIN AK_PACKAGE pk ON pk.PACKAGE_ID = pp.PACKAGE_ID
        JOIN AK_PASSENGER p ON p.PASSENGER_ID = pp.PASSENGER_ID
        WHERE pp.TRIP_ID = %s
        ORDER BY p.LAST_NAME, pk.PACKAGE_NAME
        """,
        (group_id, trip_id),
    )
    for pk in pkgs:
        charge = pk["PRICE_USD"] * nights if pk["PRICING_UNIT"] == "PER_NIGHT" else pk["PRICE_USD"]
        package_items.append({
            "passenger_id": pk["PASSENGER_ID"],
            "passenger": f"{pk['FIRST_NAME']} {pk['LAST_NAME']}",
            "package_name": pk["PACKAGE_NAME"],
            "pricing_unit": pk["PRICING_UNIT"],
            "price_usd": _money(pk["PRICE_USD"]),
            "charge": _money(charge),
        })

    # --- Entertainment fees: charged at check-in (D-029). Only guests who have been
    # checked in carry a fee (FEE_APPLIED_USD, defaulting to the catalog FEE_USD but
    # staff-overridable); reserved-but-not-checked-in guests are not charged yet. --- #
    ent_items: list[dict] = []
    ents = db.query(
        """
        SELECT r.RESERVATION_ID, e.ENTERTAINMENT_NAME, e.FEE_USD,
               (SELECT COUNT(*) FROM AK_ENT_RESERVATION_GUEST rg
                 WHERE rg.RESERVATION_ID = r.RESERVATION_ID) AS guest_count,
               (SELECT COUNT(*) FROM AK_ENT_RESERVATION_GUEST rg
                 WHERE rg.RESERVATION_ID = r.RESERVATION_ID AND rg.CHECKED_IN_AT IS NOT NULL) AS checked_in_count,
               (SELECT COALESCE(SUM(rg.FEE_APPLIED_USD), 0) FROM AK_ENT_RESERVATION_GUEST rg
                 WHERE rg.RESERVATION_ID = r.RESERVATION_ID) AS applied_total
        FROM AK_ENT_RESERVATION r
        JOIN AK_ENTERTAINMENT e ON e.ENTERTAINMENT_ID = r.ENTERTAINMENT_ID
        WHERE r.GROUP_ID = %s
        ORDER BY e.ENTERTAINMENT_NAME, r.RESERVATION_ID
        """,
        (group_id,),
    )
    for e in ents:
        charge = e["applied_total"] or Decimal("0")
        ent_items.append({
            "reservation_id": e["RESERVATION_ID"],
            "entertainment_name": e["ENTERTAINMENT_NAME"],
            "fee_usd": _money(e["FEE_USD"]),
            "guest_count": e["guest_count"],
            "checked_in_count": e["checked_in_count"],
            "charge": _money(charge),
        })

    # --- Payments and refunds (D-029). A refund hands money back, so it adds to the
    # balance; the net collected is payments minus refunds. --- #
    payments = db.query(
        """
        SELECT PAYMENT_ID, PAYMENT_DATE, AMOUNT_USD, PAYMENT_METHOD, PAYMENT_TYPE
        FROM AK_PAYMENT WHERE GROUP_ID = %s ORDER BY PAYMENT_DATE, PAYMENT_ID
        """,
        (group_id,),
    )
    # Headline totals come from the AK_V_GROUP_BALANCE view (§8) — the single SQL source of
    # truth for the group balance, replicating this function's math. The itemized lists above
    # are built in Python only for display; their subtotals sum to these view totals.
    bal = db.query_one(
        """
        SELECT CABINS_TOTAL, PACKAGES_TOTAL, ENTERTAINMENT_TOTAL, CHARGES_TOTAL,
               PAYMENTS_TOTAL, REFUNDS_TOTAL, BALANCE_DUE
        FROM AK_V_GROUP_BALANCE WHERE GROUP_ID = %s
        """,
        (group_id,),
    ) or {}
    cabins_total = bal.get("CABINS_TOTAL") or Decimal("0")
    packages_total = bal.get("PACKAGES_TOTAL") or Decimal("0")
    ent_total = bal.get("ENTERTAINMENT_TOTAL") or Decimal("0")
    charges_total = bal.get("CHARGES_TOTAL") or Decimal("0")
    payments_total = bal.get("PAYMENTS_TOTAL") or Decimal("0")
    refunds_total = bal.get("REFUNDS_TOTAL") or Decimal("0")
    balance_due = bal.get("BALANCE_DUE") or Decimal("0")

    return {
        "group_id": group_id,
        "group_name": group["GROUP_NAME"],
        "trip_id": trip_id,
        "trip_name": group["TRIP_NAME"],
        "nights": nights,
        "charges": {
            "cabins": cabin_items,
            "packages": package_items,
            "entertainment": ent_items,
            "cabins_total": _money(cabins_total),
            "packages_total": _money(packages_total),
            "entertainment_total": _money(ent_total),
            "total": _money(charges_total),
        },
        "payments": [
            {
                "payment_id": p["PAYMENT_ID"],
                "payment_date": p["PAYMENT_DATE"],
                "amount_usd": _money(p["AMOUNT_USD"]),
                "payment_method": p["PAYMENT_METHOD"],
                "payment_type": p["PAYMENT_TYPE"],
            }
            for p in payments
        ],
        "payments_total": _money(payments_total),
        "refunds_total": _money(refunds_total),
        "net_collected": _money(payments_total - refunds_total),
        "balance_due": _money(balance_due),
    }


@router.get("/groups/{group_id}/statement")
def group_statement(group_id: int, _: CurrentUser = Depends(require_booking)):
    """The group's itemized account (§8): charges minus payments, computed on the fly.
    Doubles as the check-in sheet — the entertainment section shows the fees that apply."""
    data = compute_group_statement(group_id)
    if data is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Group not found")
    return {"success": True, "data": data}
