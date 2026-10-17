import uuid
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from docmind.core.config import get_settings
from docmind.core.errors import AppError, not_found
from docmind.core.security import decode_token
from docmind.db.models import KnowledgeBase, Role, User
from docmind.db.session import get_db

Db = Annotated[Session, Depends(get_db)]

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def current_user(request: Request, db: Db) -> User:
    """Bearer token (API clients, CLI) or the httpOnly session cookie (web app).

    Cookie-authenticated writes must carry `X-Requested-With`; a cross-site HTML form can't
    set custom headers, so this blocks CSRF without a token round-trip.
    """
    auth = request.headers.get("authorization", "")
    token: str | None = None
    via_cookie = False
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    else:
        token = request.cookies.get(get_settings().session_cookie)
        via_cookie = token is not None
    claims = decode_token(token) if token else None
    if not claims:
        raise AppError(401, "UNAUTHENTICATED", "Sign in to continue")
    if via_cookie and request.method in UNSAFE_METHODS and not request.headers.get("x-requested-with"):
        raise AppError(403, "CSRF_CHECK_FAILED", "Missing X-Requested-With header")
    try:
        user_id = uuid.UUID(claims["sub"])
    except (KeyError, ValueError) as e:
        raise AppError(401, "UNAUTHENTICATED", "Sign in to continue") from e
    user = db.get(User, user_id)
    if user is None:
        raise AppError(401, "UNAUTHENTICATED", "Sign in to continue")
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def require_admin(user: CurrentUser) -> User:
    if user.role != Role.ADMIN:
        raise AppError(403, "FORBIDDEN", "Admin role required")
    return user


AdminUser = Annotated[User, Depends(require_admin)]


def parse_id(value: str, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as e:
        raise not_found(what) from e


def get_kb_for(db: Session, user: User, kb_id: str) -> KnowledgeBase:
    """Load a knowledge base, scoped to the caller's organization (404 otherwise)."""
    kb = db.scalar(
        select(KnowledgeBase).where(
            KnowledgeBase.id == parse_id(kb_id, "Knowledge base"), KnowledgeBase.org_id == user.org_id
        )
    )
    if kb is None:
        raise not_found("Knowledge base")
    return kb
