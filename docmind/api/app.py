import logging
import time
import uuid
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from docmind.api.public_cors import PublicCorsMiddleware
from docmind.api.routes import analytics, auth, chat, documents, drive, evals, health, kbs, public
from docmind.core.config import get_settings
from docmind.core.errors import install_error_handlers
from docmind.core.logging import configure_logging, request_id_var

log = logging.getLogger("docmind.http")

API_PREFIX = "/api/v1"


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    app = FastAPI(
        title="DocMind API",
        version="0.1.0",
        description="RAG knowledge assistant with validated citations and an evaluation harness.",
        docs_url="/docs",
        openapi_url="/openapi.json",
    )
    install_error_handlers(app)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-Id"],
    )
    # Added after (so it runs before) the credentialed CORS middleware.
    app.add_middleware(PublicCorsMiddleware)

    @app.middleware("http")
    async def _request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        token = request_id_var.set(rid)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            request_id_var.reset(token)
        response.headers["X-Request-Id"] = rid
        if request.url.path not in ("/health", "/ready"):
            log.info(
                "request",
                extra={
                    "extra_fields": {
                        "requestId": rid,
                        "method": request.method,
                        "path": request.url.path,
                        "status": response.status_code,
                        "ms": round((time.perf_counter() - started) * 1000, 1),
                    }
                },
            )
        return response

    app.include_router(health.router)
    for r in (
        auth.router,
        kbs.router,
        documents.router,
        drive.router,
        chat.router,
        evals.router,
        analytics.router,
        public.router,
    ):
        app.include_router(r, prefix=API_PREFIX)
    return app
