"""CORS for the public widget routes (`/api/v1/public/*`): any site in
WIDGET_ALLOWED_ORIGINS ("*" = any) may call them, without credentials. Every other route
keeps the credentialed allowlist of the main CORS middleware."""

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from docmind.core.config import get_settings

PREFIX = "/api/v1/public/"


class PublicCorsMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    def _allowed(self, origin: str | None) -> str | None:
        if not origin:
            return None
        allowed = get_settings().widget_allowed_origins
        if "*" in allowed or origin in allowed:
            return origin
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(PREFIX):
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = self._allowed(headers.get("origin"))
        cors = {
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Max-Age": "600",
            "Vary": "Origin",
        }
        if origin:
            cors["Access-Control-Allow-Origin"] = origin
        if scope["method"] == "OPTIONS" and headers.get("access-control-request-method"):
            status = 204 if origin else 403
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [(k.lower().encode(), v.encode()) for k, v in cors.items()],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                for key in ("access-control-allow-origin", "access-control-allow-credentials"):
                    if key in h:
                        del h[key]
                for k, v in cors.items():
                    h[k] = v
            await send(message)

        await self.app(scope, receive, send_with_cors)
