import secrets
import uuid
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt

from docmind.core.config import get_settings


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=10)).decode()


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), hashed.encode())
    except ValueError:
        return False


# Compared against when the email is unknown, so login timing doesn't reveal accounts.
DUMMY_HASH = hash_password(secrets.token_hex(8))


def issue_token(user_id: uuid.UUID, org_id: uuid.UUID, role: str) -> tuple[str, datetime]:
    s = get_settings()
    exp = datetime.now(UTC) + timedelta(hours=s.session_ttl_hours)
    token = jwt.encode(
        {"sub": str(user_id), "org": str(org_id), "role": role, "exp": exp}, s.jwt_secret, algorithm="HS256"
    )
    return token, exp


def decode_token(token: str) -> dict[str, str] | None:
    try:
        data: dict[str, str] = jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"])
        return data
    except jwt.PyJWTError:
        return None


def new_public_key() -> str:
    return "pk_" + secrets.token_urlsafe(18)
