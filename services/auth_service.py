"""Authentication & account self-service (handoff milestone 1).

- POST /auth/login              username + password -> JWT (+ must_change_password flag)
- GET  /auth/me                 current account from the bearer token
- POST /auth/change-password    change own password; clears MUST_CHANGE_PASSWORD; may
                                also set the security question + answer (first sign-in)
- POST /auth/recovery/question  username -> that account's security question (D-039)
- POST /auth/recovery/reset     username + answer + new password -> self-service reset
"""
import pymysql
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from services.booking_service import PassengerIn
from utilities import audit, db, security
from utilities.security import Password
from utilities.rbac import CurrentUser, get_current_user

router = APIRouter(prefix="/auth", tags=["auth"])

# Brute-force throttle: after this many failures for one username inside the window, refuse
# further attempts (counted from the append-only, indexed AK_AUDIT_LOG). Applies to sign-in
# (LOGIN_FAIL) and self-service recovery (RECOVERY_FAIL).
_MAX_FAILS = 8
_WINDOW_MIN = 15


def _rate_limited(username: str, action: str) -> bool:
    row = db.query_one(
        """
        SELECT COUNT(*) AS c FROM AK_AUDIT_LOG
        WHERE ACTION = %s AND ACTOR_USERNAME = %s
          AND OCCURRED_AT >= (NOW() - INTERVAL %s MINUTE)
        """,
        (action, username, _WINDOW_MIN),
    )
    return (row["c"] if row else 0) >= _MAX_FAILS


def _too_many() -> HTTPException:
    return HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many attempts. Please wait a few minutes and try again.",
    )


def _identity(account_id: int, account_type: str) -> tuple[str, int | None]:
    """Display name and, for a passenger, their PASSENGER_ID — for the UI header and portal scoping."""
    if account_type == "STAFF":
        row = db.query_one(
            "SELECT FIRST_NAME, LAST_NAME FROM AK_STAFF_ACCOUNT WHERE ACCOUNT_ID = %s",
            (account_id,),
        )
        return (f"{row['FIRST_NAME']} {row['LAST_NAME']}", None) if row else ("Staff", None)
    row = db.query_one(
        """
        SELECT p.PASSENGER_ID, p.FIRST_NAME, p.LAST_NAME
        FROM AK_PASSENGER_ACCOUNT pa JOIN AK_PASSENGER p ON p.PASSENGER_ID = pa.PASSENGER_ID
        WHERE pa.ACCOUNT_ID = %s
        """,
        (account_id,),
    )
    return (f"{row['FIRST_NAME']} {row['LAST_NAME']}", row["PASSENGER_ID"]) if row else ("Guest", None)


class LoginIn(BaseModel):
    username: str
    password: str


class ChangePasswordIn(BaseModel):
    current_password: str
    new_password: Password
    # Optional; the first-sign-in flow sends both to set the recovery question (D-039).
    security_question: str | None = Field(default=None, max_length=255)
    security_answer: str | None = Field(default=None, min_length=1)


class RecoveryQuestionIn(BaseModel):
    username: str


class RecoveryResetIn(BaseModel):
    username: str
    answer: str = Field(min_length=1)
    new_password: Password


class RegisterIn(PassengerIn):
    """Self sign-up: a guest's full master-record fields (reusing the booking desk's
    PassengerIn validation, so the CHECKs are mirrored to clean 422s) plus the password
    they choose for themselves."""
    password: Password


@router.post("/login")
def login(body: LoginIn):
    if _rate_limited(body.username, "LOGIN_FAIL"):
        raise _too_many()
    row = db.query_one(
        """
        SELECT ACCOUNT_ID, PASSWORD_HASH, IS_ACTIVE, MUST_CHANGE_PASSWORD, ACCOUNT_TYPE
        FROM AK_USER_ACCOUNT WHERE USERNAME = %s
        """,
        (body.username,),
    )
    # Uniform error (don't reveal which part failed).
    if (
        not row
        or row["IS_ACTIVE"] != "T"
        or not security.verify_password(body.password, row["PASSWORD_HASH"])
    ):
        audit.record(
            "LOGIN_FAIL",
            actor_id=row["ACCOUNT_ID"] if row else None,
            actor_name=body.username,
            target_type="SESSION",
            details="invalid credentials",
        )
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    permission_level = None
    if row["ACCOUNT_TYPE"] == "STAFF":
        staff = db.query_one(
            "SELECT PERMISSION_LEVEL FROM AK_STAFF_ACCOUNT WHERE ACCOUNT_ID = %s",
            (row["ACCOUNT_ID"],),
        )
        permission_level = staff["PERMISSION_LEVEL"] if staff else None

    display_name, passenger_id = _identity(row["ACCOUNT_ID"], row["ACCOUNT_TYPE"])

    token = security.create_token(
        {
            "sub": row["ACCOUNT_ID"],
            "username": body.username,
            "account_type": row["ACCOUNT_TYPE"],
            "permission_level": permission_level,
        }
    )
    audit.record(
        "LOGIN_OK",
        actor_id=row["ACCOUNT_ID"],
        actor_name=body.username,
        target_type="SESSION",
        details=f"{row['ACCOUNT_TYPE'].lower()} sign-in",
    )
    return {
        "success": True,
        "access_token": token,
        "token_type": "bearer",
        "account_type": row["ACCOUNT_TYPE"],
        "permission_level": permission_level,
        "must_change_password": row["MUST_CHANGE_PASSWORD"] == "T",
        "display_name": display_name,
        "passenger_id": passenger_id,
    }


@router.post("/register", status_code=201)
def register(body: RegisterIn):
    """Public self sign-up for a guest, so they can book without going through staff.

    A returning guest (already on file from a staff booking) is matched by email and
    simply given a login over their existing record, so their booking history carries
    across; a brand-new guest gets a fresh passenger record. Because the guest sets
    their own password here, the login is ready to use at once — no forced change on
    first sign-in (MUST_CHANGE_PASSWORD='F'), unlike a staff-provisioned login. On
    success a bearer token is returned, so the client is signed straight in.
    """
    email = body.email
    # A login already exists on this email -> don't create a second; point them to sign in.
    if db.query_one("SELECT ACCOUNT_ID FROM AK_USER_ACCOUNT WHERE USERNAME = %s", (email,)):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="An account with this email already exists. Please sign in instead.",
        )

    by_email = db.query_one("SELECT PASSENGER_ID FROM AK_PASSENGER WHERE EMAIL = %s", (email,))
    by_phone = db.query_one("SELECT PASSENGER_ID FROM AK_PASSENGER WHERE PHONE = %s", (body.phone,))

    # Phone is a unique business key. If it belongs to someone other than the email match
    # (or the email is new), we can't tell whose number it is, so refuse rather than guess
    # or trip the UNIQUE constraint mid-insert.
    if by_phone and (not by_email or by_phone["PASSENGER_ID"] != by_email["PASSENGER_ID"]):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="That phone number is already registered to another guest.",
        )

    linked = by_email is not None
    try:
        with db.transaction() as cur:
            if linked:
                passenger_id = by_email["PASSENGER_ID"]  # returning guest: keep their master record intact
            else:
                cur.execute(
                    """
                    INSERT INTO AK_PASSENGER
                        (FIRST_NAME, LAST_NAME, DATE_OF_BIRTH, GENDER, NATIONALITY, EMAIL, PHONE,
                         STREET_ADDRESS, CITY, STATE, COUNTRY, POSTAL_CODE)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (body.first_name, body.last_name, body.date_of_birth, body.gender.value,
                     body.nationality, email, body.phone, body.street_address, body.city,
                     body.state, body.country, body.postal_code),
                )
                passenger_id = cur.lastrowid

            # AK_USER_ACCOUNT has an AFTER INSERT audit trigger (D-044) that reads the actor from
            # session vars. A self sign-up's actor is the guest, whose account id isn't known until
            # the insert returns, so name them by email now; CREATED_BY stays NULL (no admin creator).
            audit.set_actor(actor_name=email, cur=cur)
            cur.execute(
                """
                INSERT INTO AK_USER_ACCOUNT
                    (USERNAME, PASSWORD_HASH, IS_ACTIVE, MUST_CHANGE_PASSWORD, CREATED_DATE, CREATED_BY, ACCOUNT_TYPE)
                VALUES (%s, %s, 'T', 'F', NOW(), NULL, 'PASSENGER')
                """,
                (email, security.hash_password(body.password)),
            )
            account_id = cur.lastrowid
            cur.execute(
                "INSERT INTO AK_PASSENGER_ACCOUNT (ACCOUNT_ID, PASSENGER_ID) VALUES (%s, %s)",
                (account_id, passenger_id),
            )
            audit.record(
                "PASSENGER_SELF_REGISTER", actor_id=account_id, actor_name=email,
                target_type="ACCOUNT", target_id=account_id,
                details="linked a login to an existing guest" if linked else "new self sign-up",
                cur=cur,
            )
    except pymysql.err.IntegrityError as e:
        # A concurrent sign-up could still collide on the unique email/phone between our
        # pre-check and the insert; map it to the same clean 409.
        if e.args and e.args[0] == 1062:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail="An account with this email or phone already exists. Please sign in.",
            )
        raise

    display_name, passenger_id_out = _identity(account_id, "PASSENGER")
    token = security.create_token(
        {"sub": account_id, "username": email, "account_type": "PASSENGER", "permission_level": None}
    )
    return {
        "success": True,
        "access_token": token,
        "token_type": "bearer",
        "account_id": account_id,
        "account_type": "PASSENGER",
        "permission_level": None,
        "must_change_password": False,
        "display_name": display_name,
        "passenger_id": passenger_id_out,
    }


@router.get("/me")
def me(user: CurrentUser = Depends(get_current_user)):
    display_name, passenger_id = _identity(user.account_id, user.account_type)
    return {
        "success": True,
        "account_id": user.account_id,
        "username": user.username,
        "account_type": user.account_type,
        "permission_level": user.permission_level,
        "must_change_password": user.must_change_password,
        "display_name": display_name,
        "passenger_id": passenger_id,
    }


@router.post("/change-password")
def change_password(body: ChangePasswordIn, user: CurrentUser = Depends(get_current_user)):
    row = db.query_one(
        "SELECT PASSWORD_HASH FROM AK_USER_ACCOUNT WHERE ACCOUNT_ID = %s",
        (user.account_id,),
    )
    if not security.verify_password(body.current_password, row["PASSWORD_HASH"]):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect")
    if body.new_password == body.current_password:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="New password must differ from the current one"
        )

    # A question with no answer (or the reverse) is a client bug; require both or neither.
    set_question = body.security_question is not None or body.security_answer is not None
    if set_question and not (body.security_question and body.security_answer):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="A security question needs both the question and an answer",
        )

    # Name the actor on this connection so the AK_USER_ACCOUNT audit trigger records
    # that this account changed its own password (actor == target == self-service).
    audit.set_actor(user)
    if set_question:
        db.execute(
            """
            UPDATE AK_USER_ACCOUNT
            SET PASSWORD_HASH = %s, MUST_CHANGE_PASSWORD = 'F',
                SECURITY_QUESTION = %s, SECURITY_ANSWER_HASH = %s
            WHERE ACCOUNT_ID = %s
            """,
            (
                security.hash_password(body.new_password),
                body.security_question.strip(),
                security.hash_answer(body.security_answer),
                user.account_id,
            ),
        )
    else:
        db.execute(
            """
            UPDATE AK_USER_ACCOUNT
            SET PASSWORD_HASH = %s, MUST_CHANGE_PASSWORD = 'F'
            WHERE ACCOUNT_ID = %s
            """,
            (security.hash_password(body.new_password), user.account_id),
        )
    return {"success": True, "message": "Password changed"}


@router.post("/recovery/question")
def recovery_question(body: RecoveryQuestionIn):
    """Return the account's security question so the user can answer it. Note: this
    reveals whether a username exists (user enumeration). Acceptable for this project's
    self-service recovery demo; harden (uniform response + rate limit) before production."""
    row = db.query_one(
        """
        SELECT SECURITY_QUESTION, SECURITY_ANSWER_HASH, IS_ACTIVE
        FROM AK_USER_ACCOUNT WHERE USERNAME = %s
        """,
        (body.username,),
    )
    if not row or row["IS_ACTIVE"] != "T" or not row["SECURITY_QUESTION"] or not row["SECURITY_ANSWER_HASH"]:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail="No security question is set for this account. Ask a CARE admin to reset it.",
        )
    return {"success": True, "question": row["SECURITY_QUESTION"]}


@router.post("/recovery/reset")
def recovery_reset(body: RecoveryResetIn):
    """Verify the security answer and set a new password (self-service, D-039)."""
    if _rate_limited(body.username, "RECOVERY_FAIL"):
        raise _too_many()
    row = db.query_one(
        """
        SELECT ACCOUNT_ID, SECURITY_ANSWER_HASH, IS_ACTIVE
        FROM AK_USER_ACCOUNT WHERE USERNAME = %s
        """,
        (body.username,),
    )
    if (
        not row
        or row["IS_ACTIVE"] != "T"
        or not row["SECURITY_ANSWER_HASH"]
        or not security.verify_answer(body.answer, row["SECURITY_ANSWER_HASH"])
    ):
        # Record the miss so repeated wrong answers trip the throttle above, then give a
        # uniform message (don't say whether the username or the answer was wrong).
        audit.record(
            "RECOVERY_FAIL",
            actor_id=row["ACCOUNT_ID"] if row else None,
            actor_name=body.username,
            target_type="SESSION",
            details="incorrect security answer",
        )
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="That answer is not correct")

    # Self-service recovery: the actor is the account itself (no admin, no JWT), so the
    # audit trigger records this account resetting its own password.
    audit.set_actor(actor_id=row["ACCOUNT_ID"], actor_name=body.username)
    db.execute(
        """
        UPDATE AK_USER_ACCOUNT
        SET PASSWORD_HASH = %s, MUST_CHANGE_PASSWORD = 'F'
        WHERE ACCOUNT_ID = %s
        """,
        (security.hash_password(body.new_password), row["ACCOUNT_ID"]),
    )
    return {"success": True, "message": "Password reset"}
