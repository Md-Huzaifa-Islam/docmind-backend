from fastapi import APIRouter, Request, Response
from sqlalchemy import func, select

from docmind.api.deps import CurrentUser, Db
from docmind.api.schemas import LoginIn, LoginOut, UserOut
from docmind.core import ratelimit
from docmind.core.config import get_settings
from docmind.core.errors import AppError
from docmind.core.security import DUMMY_HASH, issue_token, verify_password
from docmind.db.models import Organization, User

router = APIRouter(tags=["auth"])


def user_out(db: Db, user: User) -> UserOut:
    org = db.get(Organization, user.org_id)
    return UserOut(
        id=user.id,
        email=user.email,
        name=user.name,
        role=user.role.value,
        org_id=user.org_id,
        org_name=org.name if org else "",
    )


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post("/auth/login", response_model=LoginOut)
def login(body: LoginIn, request: Request, response: Response, db: Db) -> LoginOut:
    """Returns a bearer token and also sets it as an httpOnly session cookie."""
    s = get_settings()
    email = body.email.lower()
    ratelimit.enforce(f"login:{client_ip(request)}:{email}", s.login_rate_limit_per_minute)
    user = db.scalar(select(User).where(func.lower(User.email) == email))
    ok = verify_password(body.password, user.password_hash if user else DUMMY_HASH)
    if user is None or not ok:
        raise AppError(401, "INVALID_CREDENTIALS", "Email or password is incorrect")
    token, exp = issue_token(user.id, user.org_id, user.role.value)
    response.set_cookie(
        s.session_cookie,
        token,
        httponly=True,
        secure=s.cookie_secure,
        samesite="lax",
        max_age=s.session_ttl_hours * 3600,
        path="/",
    )
    return LoginOut(token=token, expires_at=exp, user=user_out(db, user))


@router.post("/auth/logout", status_code=204)
def logout(response: Response) -> Response:
    response.delete_cookie(get_settings().session_cookie, path="/")
    response.status_code = 204
    return response


@router.get("/me", response_model=UserOut)
def me(user: CurrentUser, db: Db) -> UserOut:
    return user_out(db, user)
