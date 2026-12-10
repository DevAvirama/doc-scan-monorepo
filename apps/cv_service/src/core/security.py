"""Controles de seguridad ASGI: límite de payload streaming, CORS en errores y rate limiting acotado."""

from collections import OrderedDict, deque
import ipaddress
import os
import time

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def _normalize_ip(candidate: str) -> str | None:
    raw = candidate.strip()
    if not raw:
        return None
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


def get_client_ip(request: Request) -> str:
    """
    Obtiene la IP del cliente para cuota local por instancia.
    En Cloud Run directo (*.run.app, K_SERVICE definido), Google Front End añade la IP
    verificada del cliente al final de X-Forwarded-For. Se valida sintaxis IP estricta.
    """
    if os.environ.get("K_SERVICE"):
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            for candidate in reversed(parts):
                valid_ip = _normalize_ip(candidate)
                if valid_ip:
                    return valid_ip
    if request.client and request.client.host:
        valid_direct = _normalize_ip(request.client.host)
        return valid_direct or request.client.host[:64]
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
    """
    Limitador de tasa en memoria por instancia con expiración de claves inactivas
    y cota máxima de entradas (LRU) para evitar crecimiento indefinido de RAM.
    """

    def __init__(
        self,
        max_requests: int = 6,
        window_seconds: int = 60,
        max_keys: int = 2048,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_keys = max(1, max_keys)
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def _prune_expired(self, cutoff: float) -> None:
        expired_keys: list[str] = []
        for k, bucket in self._hits.items():
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                expired_keys.append(k)
        for k in expired_keys:
            self._hits.pop(k, None)

    def check(self, key: str) -> tuple[bool, int]:
        """Retorna (permitido, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window_seconds

        self._prune_expired(cutoff)

        bucket = self._hits.get(key)
        if bucket is not None:
            self._hits.move_to_end(key)
        else:
            while len(self._hits) >= self.max_keys:
                self._hits.popitem(last=False)
            bucket = deque()
            self._hits[key] = bucket

        if len(bucket) >= self.max_requests:
            retry_after = max(1, int(self.window_seconds - (now - bucket[0])) + 1)
            return False, retry_after

        bucket.append(now)
        return True, 0

    @property
    def active_keys_count(self) -> int:
        return len(self._hits)

    def reset(self) -> None:
        self._hits.clear()


class _PayloadTooLargeError(Exception):
    pass


def _build_413_response(request: Request, allowed_origins: list[str]) -> JSONResponse:
    return apply_cors_headers(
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
        allowed_origins,
    )


class BodySizeLimitMiddleware:
    """
    Middleware ASGI que corta cuerpos HTTP mayores a max_bytes devolviendo 413.
    Intercepta también `send` si el parser multipart interno captura la excepción de lectura
    e intenta degradar la respuesta a 400, garantizando siempre HTTP 413 + CORS.
    """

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
                    res = _build_413_response(request, self.allowed_origins)
                    await res(scope, receive, send)
                    return
            except ValueError:
                pass

        received = 0
        exceeded = False
        response_started = False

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

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if exceeded:
                # Suprimir respuesta 400 interna si el parser multipart capturó _PayloadTooLargeError
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _PayloadTooLargeError:
            pass

        if exceeded and not response_started:
            res = _build_413_response(request, self.allowed_origins)
            await res(scope, receive, send)
