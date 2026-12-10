import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from src.api.routes import router
from src.core.config import settings
from src.core.logging_utils import log_event
from src.core.security import BodySizeLimitMiddleware, apply_cors_headers

app = FastAPI(
    title="Doc-Scan Multimodal Extraction API",
    version="1.1.0",
    description=(
        "Microservicio de extracción multimodal efímera (imágenes y PDF) con OpenCV, "
        "Gemini Structured Outputs y verificación aritmética determinista."
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins_list,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
)
app.add_middleware(
    BodySizeLimitMiddleware,
    max_bytes=settings.max_body_size_bytes,
    allowed_origins=settings.allowed_origins_list,
)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    res = JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )
    return apply_cors_headers(request, res, settings.allowed_origins_list)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Evita filtrar stack traces, rutas literales arbitrarias o secretos y preserva CORS."""
    route = request.scope.get("route")
    route_template = getattr(route, "path", "<unmatched>")
    log_event(
        "unhandled_exception",
        level=logging.ERROR,
        status_code=500,
        method=request.method,
        route=route_template,
        error_type=type(exc).__name__,
    )
    res = JSONResponse(
        status_code=500,
        content={
            "detail": {
                "error": "INTERNAL_SERVER_ERROR",
                "message": "Error interno al procesar el documento.",
            }
        },
    )
    return apply_cors_headers(request, res, settings.allowed_origins_list)


@app.get("/health", tags=["System"])
def root_health_check():
    return {
        "status": "ok",
        "service": "doc-scan-api",
        "model": settings.gemini_model,
    }


app.include_router(router, prefix="/api")
app.include_router(router, prefix="/api/v1")
