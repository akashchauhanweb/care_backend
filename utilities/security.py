"""Password hashing and JWT helpers.

Passwords are hashed with bcrypt (never stored in plaintext). Auth tokens are
stateless JWTs verified in-app (no API Gateway authorizer). Used from milestone 2
(auth & accounts) onward.
"""
import datetime
from typing import Annotated

import bcrypt
import jwt
from pydantic import AfterValidator

from config import settings

# --------------------------------------------------------------------------- #
# Password policy — one definition shared by every model that takes a user-chosen
# password, so the server rule can't drift from the web UI (SetPasswordPage).
# --------------------------------------------------------------------------- #
MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 72  # bcrypt ignores bytes past 72; reject rather than silently truncate


def password_problem(pw: str) -> str | None:
    """None if `pw` meets the account password policy, else a user-facing reason.
    Policy mirrors the web UI: 10-72 characters, with at least one letter and one digit."""
    if len(pw) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if len(pw) > MAX_PASSWORD_LENGTH:
        return f"Password must be at most {MAX_PASSWORD_LENGTH} characters."
    if not any(c.isalpha() for c in pw):
        return "Password must include a letter."
    if not any(c.isdigit() for c in pw):
        return "Password must include a number."
    return None


def _validate_password(pw: str) -> str:
    problem = password_problem(pw)
    if problem:
        raise ValueError(problem)
    return pw


# A pydantic field type that enforces the policy once; every model that accepts a
# user-chosen password uses it (register, change, reset, staff create).
Password = Annotated[str, AfterValidator(_validate_password)]


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except (ValueError, TypeError):
        return False


# Security-question answers are hashed like passwords (never stored in plaintext),
# but normalized first (trimmed + lowercased) so "God", "god " and "GOD" all match.
def normalize_answer(answer: str) -> str:
    return answer.strip().lower()


def hash_answer(answer: str) -> str:
    return hash_password(normalize_answer(answer))


def verify_answer(answer: str, hashed: str) -> bool:
    return verify_password(normalize_answer(answer), hashed)


def create_token(claims: dict, expires_minutes: int | None = None) -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    exp = now + datetime.timedelta(minutes=expires_minutes or settings.JWT_EXPIRES_MINUTES)
    payload = {**claims, "iat": now, "exp": exp}
    return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


def decode_token(token: str) -> dict:
    """Decode and verify a JWT. Raises jwt.PyJWTError subclasses on failure."""
    return jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
