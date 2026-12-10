"""Password hashing and JWT helpers.

Passwords are hashed with bcrypt (never stored in plaintext). Auth tokens are
stateless JWTs verified in-app (no API Gateway authorizer). Used from milestone 2
(auth & accounts) onward.
"""
import datetime

import bcrypt
import jwt

from config import settings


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
