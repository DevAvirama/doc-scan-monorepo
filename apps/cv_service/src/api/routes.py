import logging
import time

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.responses import JSONResponse

from src.api.deps import get_document_extractor, get_image_processor, get_rate_limiter
from src.core.config import settings
from src.core.logging_utils import log_event
from src.core.security import SlidingWindowRateLimiter, apply_cors_headers, get_client_ip
from src.domain.schemas import ExtractionResponse, QualityMetrics
from src.domain.verification import normalize_and_verify
from src.services.extractor import (
    DocumentExtractorService,
    VisionProviderError,
    VisionSafetyBlockError,
    VisionTimeoutError,
)
from src.services.file_validator import FileValidationError, validate_uploaded_file
from src.services.image_processor import ImageProcessorService, InvalidImageError

router = APIRouter()


@router.get("/health", tags=["System"])
def health_check():
    return {"status": "ok", "service": "cv_service"}


@router.post(
    "/extract",
    response_model=ExtractionResponse,
    status_code=status.HTTP_200_OK,
    tags=["Extraction"],
)
async def extract_document(
    request: Request,
    file: UploadFile = File(...),
    processor: ImageProcessorService = Depends(get_image_processor),
    extractor: DocumentExtractorService = Depends(get_document_extractor),
    rate_limiter: SlidingWindowRateLimiter = Depends(get_rate_limiter),
):
    start_time = time.perf_counter()

    # 1. Rate limiting por IP
    client_ip = get_client_ip(request)
    allowed, retry_after = rate_limiter.check(client_ip)
    if not allowed:
        log_event(
            "extract_rate_limited",
            level=logging.WARNING,
            status_code=429,
            retry_after_s=retry_after,
        )
        res = JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={
                "detail": {
                    "error": "RATE_LIMIT_EXCEEDED",
                    "message": "Demasiadas solicitudes seguidas. Espera unos segundos e intenta nuevamente.",
                }
            },
            headers={"Retry-After": str(retry_after)},
        )
        return apply_cors_headers(request, res, settings.allowed_origins_list)

    # 2. Lectura efímera en memoria y validación real de tamaño + magic bytes
    raw_bytes = await file.read()
    try:
        validated = validate_uploaded_file(
            raw_bytes=raw_bytes,
            declared_content_type=file.content_type,
            max_bytes=settings.max_file_size_bytes,
        )
    except FileValidationError as exc:
        log_event(
            "extract_validation_failed",
            level=logging.WARNING,
            status_code=exc.status_code,
            error_code=exc.code,
            file_size_bytes=len(raw_bytes),
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": exc.code, "message": exc.message},
        ) from exc

    # 3. Preprocesamiento visual en memoria (solo imágenes) o paso directo (PDF)
    if validated.is_pdf:
        quality_metrics = QualityMetrics(
            is_blurry=False,
            blur_score=0.0,
            media_type="application/pdf",
            blur_check_applicable=False,
        )
        payload_bytes = validated.raw_bytes
        payload_mime = "application/pdf"
    else:
        try:
            processed = processor.process(
                validated.raw_bytes, media_type=validated.detected_mime
            )
        except InvalidImageError as exc:
            log_event(
                "extract_invalid_image",
                level=logging.WARNING,
                status_code=400,
                media_type=validated.detected_mime,
                file_size_bytes=validated.size_bytes,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"error": "INVALID_IMAGE_DATA", "message": str(exc)},
            ) from exc

        if processed.metrics.is_blurry:
            log_event(
                "extract_rejected_blurry",
                level=logging.INFO,
                status_code=422,
                media_type=validated.detected_mime,
                blur_score=processed.metrics.blur_score,
                file_size_bytes=validated.size_bytes,
            )
            res = JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content={
                    "error": "IMAGE_TOO_BLURRY",
                    "blur_score": processed.metrics.blur_score,
                    "message": "La nitidez de la imagen es insuficiente para una extracción precisa.",
                },
            )
            return apply_cors_headers(request, res, settings.allowed_origins_list)

        quality_metrics = processed.metrics
        payload_bytes = processed.image_bytes
        payload_mime = "image/jpeg"

    # 4. Inferencia multimodal asíncrona con Gemini
    try:
        extracted = await extractor.extract(payload_bytes, mime_type=payload_mime)
    except VisionSafetyBlockError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": "CONTENT_SAFETY_BLOCKED", "message": str(exc)},
        ) from exc
    except VisionTimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail={"error": "VISION_TIMEOUT", "message": str(exc)},
        ) from exc
    except VisionProviderError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"error": "VISION_PROVIDER_ERROR", "message": str(exc)},
        ) from exc

    # 5. Verificación determinista post-LLM (Decimal + chequeo aritmético)
    normalized_data, verification = normalize_and_verify(extracted)
    elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)

    # 6. Logging estructurado en JSON sin PII
    log_event(
        "extract_succeeded",
        level=logging.INFO,
        status_code=200,
        media_type=validated.detected_mime,
        file_size_bytes=validated.size_bytes,
        blur_score=quality_metrics.blur_score,
        document_type=normalized_data.document_type.value,
        items_count=len(normalized_data.items),
        has_discrepancy=verification.has_discrepancy,
        tax_mode=verification.tax_mode,
        latency_ms=elapsed_ms,
    )

    return ExtractionResponse(
        status="success",
        processing_time_ms=elapsed_ms,
        quality_metrics=quality_metrics,
        extracted_data=normalized_data,
        verification=verification,
    )
