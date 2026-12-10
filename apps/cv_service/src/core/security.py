"""Controles de seguridad ASGI: límite de payload, CORS en errores y rate limiting por IP."""

from collections import defaultdict, deque
import os
import time

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def get_client_ip(request: Request) -> str:
    """En Cloud Run (K_SERVICE definido), toma la última IP añadida por el proxy GFE."""
    if os.environ.get("K_SERVICE"):
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            parts = [ip.strip() for ip in xff.split(",") if ip.strip()]
            if parts:
                return parts[-1]
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def apply_cors_headers(
    request: Request, response: JSONResponse, allowed_origins: list[str]
) -> JSONResponse:
    """Preserva cabeceras CORS en respuestas de error (400, 413, 422, 429, 500, 502, 504)."""
    origin = request.headers.get("origin")
    if origin and origin in allowed_origins:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
    return response


class SlidingWindowRateLimiter:
    """Limitador de tasa en memoria por IP (ventana deslizante sin estado externo)."""

    def __init__(self, max_requests: int = 6, window_seconds: int = 60) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> tuple[bool, int]:
        """Retorna (permitido, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        bucket = self._hits[key]

        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= self.max_requests:
            retry_after = max(1, int(self.window_seconds - (now - bucket[0])) + 1)
            return False, retry_after

        bucket.append(now)
        return True, 0

    def reset(self) -> None:
        self._hits.clear()


class _PayloadTooLargeError(Exception):
    pass


class BodySizeLimitMiddleware:
    """Middleware ASGI que corta cuerpos HTTP mayores a max_bytes devolviendo 413."""

    def __init__(
        self,
        app: ASGIApp,
        max_bytes: int,
        allowed_origins: list[str],
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.allowed_origins = allowed_origins

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > self.max_bytes:
                    res = apply_cors_headers(
                        request,
                        JSONResponse(
                            status_code=413,
                            content={
                                "detail": {
                                    "error": "FILE_TOO_LARGE",
                                    "message": "El archivo supera el límite máximo permitido de 5 MB.",
                                }
                            },
                        ),
                        self.allowed_origins,
                    )
                    await res(scope, receive, send)
                    return
            except ValueError:
                pass

        received = 0
        exceeded = False

        async def limited_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                body = message.get("body", b"")
                received += len(body)
                if received > self.max_bytes:
                    exceeded = True
                    raise _PayloadTooLargeError()
            return message

        try:
            await self.app(scope, limited_receive, send)
        except _PayloadTooLargeError:
            if exceeded:
                res = apply_cors_headers(
                    request,
                    JSONResponse(
                        status_code=413,
                        content={
                            "detail": {
                                "error": "FILE_TOO_LARGE",
                                "message": "El archivo supera el límite máximo permitido de 5 MB.",
                            }
                        },
                    ),
                    self.allowed_origins,
                )
                await res(scope, receive, send)
