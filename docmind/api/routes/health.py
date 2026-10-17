from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from docmind.core.redis import get_redis
from docmind.db.session import get_engine

router = APIRouter(tags=["health"])


@router.get("/health")
def health() -> dict[str, str]:
    """Liveness: the process is up."""
    return {"status": "ok"}


@router.get("/ready", response_model=None)
def ready() -> dict[str, object] | JSONResponse:
    """Readiness: Postgres (with pgvector) and Redis are reachable."""
    checks: dict[str, str] = {}
    try:
        with get_engine().connect() as c:
            c.execute(text("SELECT 1"))
        checks["database"] = "up"
    except Exception:
        checks["database"] = "down"
    try:
        get_redis().ping()
        checks["redis"] = "up"
    except Exception:
        checks["redis"] = "down"
    ok = all(v == "up" for v in checks.values())
    body: dict[str, object] = {"status": "ok" if ok else "degraded", "checks": checks}
    return body if ok else JSONResponse(body, status_code=503)
