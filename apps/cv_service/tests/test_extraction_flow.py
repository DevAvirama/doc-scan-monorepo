from decimal import Decimal
import io
import struct
import zlib

import cv2
import httpx
import numpy as np
from pypdf import PdfWriter
import pytest

from src.api.deps import get_document_extractor, get_rate_limiter
from src.core.config import settings
from src.core.security import SlidingWindowRateLimiter
from src.domain.schemas import DocumentType, ExtractedData, ReceiptItem
from src.domain.verification import normalize_and_verify
from src.main import app
from src.services.extractor import (
    VisionProviderError,
    VisionSafetyBlockError,
    VisionTimeoutError,
)
from tests.conftest import MockDocumentExtractorService

ALLOWED_ORIGIN = "https://www.santiagoavirama.dev"


def _make_sharp_jpeg_bytes() -> bytes:
    canvas = np.zeros((800, 800, 3), dtype=np.uint8)
    cv2.putText(
        canvas,
        "FACTURA DE VENTA #001",
        (60, 200),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.2,
        (255, 255, 255),
        2,
    )
    cv2.putText(
        canvas, "TOTAL: 45000", (60, 400), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (255, 255, 255), 2
    )
    _, buffer = cv2.imencode(".jpg", canvas)
    return buffer.tobytes()


def _make_blurry_jpeg_bytes() -> bytes:
    canvas = np.zeros((400, 400, 3), dtype=np.uint8)
    cv2.putText(
        canvas, "TEXTO ILEGIBLE", (50, 200), cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 255, 255), 2
    )
    blurred = cv2.GaussianBlur(canvas, (65, 65), 0)
    _, buffer = cv2.imencode(".jpg", blurred)
    return buffer.tobytes()


def _make_valid_pdf_bytes(encrypted: bool = False, extra_metadata_text: str = "") -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    if extra_metadata_text:
        writer.add_metadata({"/Subject": extra_metadata_text})
    if encrypted:
        writer.encrypt("clave-prueba")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_png_header_bomb(width: int = 10000, height: int = 10000) -> bytes:
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
    ihdr_chunk = struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
    return b"\x89PNG\r\n\x1a\n" + ihdr_chunk + b"\x00\x00\x00\x00IEND\xaeB`\x82"


def test_health_check(client):
    v1_res = client.get("/api/v1/health")
    assert v1_res.status_code == 200
    assert v1_res.json() == {"status": "ok", "service": "cv_service"}

    root_res = client.get("/health")
    assert root_res.status_code == 200
    assert root_res.json()["status"] == "ok"
    assert root_res.json()["service"] == "doc-scan-api"


def test_extract_valid_sharp_receipt(client):
    jpeg_bytes = _make_sharp_jpeg_bytes()

    response = client.post(
        "/api/extract",
        files={"file": ("recibo_nitido.jpg", jpeg_bytes, "image/jpeg")},
        headers={"Origin": ALLOWED_ORIGIN},
    )

    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
    data = response.json()
    assert data["status"] == "success"
    assert data["quality_metrics"]["is_blurry"] is False
    assert data["quality_metrics"]["media_type"] == "image/jpeg"
    assert data["quality_metrics"]["blur_check_applicable"] is True
    assert data["extracted_data"]["merchant_name"] == "Comercio de Prueba S.A.S."
    assert Decimal(data["extracted_data"]["total_amount"]) == Decimal("45000.00")
    assert data["verification"]["verification_performed"] is True
    assert data["verification"]["is_consistent"] is True
    assert data["verification"]["has_discrepancy"] is False


def test_extract_valid_pdf_and_allow_literal_encrypt_text(client, mock_extractor):
    # Un PDF válido que menciona "/Encrypt" en metadatos/texto NO debe ser rechazado por falso positivo
    pdf_bytes = _make_valid_pdf_bytes(encrypted=False, extra_metadata_text="Manual sobre /Encrypt")

    response = client.post(
        "/api/extract",
        files={"file": ("factura.pdf", pdf_bytes, "application/pdf")},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["quality_metrics"]["media_type"] == "application/pdf"
    assert data["quality_metrics"]["blur_check_applicable"] is False
    assert data["quality_metrics"]["is_blurry"] is False
    assert mock_extractor.last_mime_type == "application/pdf"


def test_reject_blurry_receipt_preserves_cors(client):
    response = client.post(
        "/api/extract",
        files={"file": ("recibo_borroso.jpg", _make_blurry_jpeg_bytes(), "image/jpeg")},
        headers={"Origin": ALLOWED_ORIGIN},
    )

    assert response.status_code == 422
    assert response.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
    data = response.json()
    assert data["error"] == "IMAGE_TOO_BLURRY"
    assert "blur_score" in data


def test_reject_image_decompression_bomb_before_opencv(client):
    bomb_png = _make_png_header_bomb(10000, 10000)  # 100 MP en apenas ~60 bytes
    response = client.post(
        "/api/extract",
        files={"file": ("bomba.png", bomb_png, "image/png")},
        headers={"Origin": ALLOWED_ORIGIN},
    )

    assert response.status_code == 413
    assert response.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
    assert response.json()["detail"]["error"] == "IMAGE_DIMENSIONS_EXCEEDED"


def test_reject_unsupported_mime_type(client):
    response = client.post(
        "/api/extract",
        files={"file": ("notas.txt", b"hola mundo", "text/plain")},
        headers={"Origin": ALLOWED_ORIGIN},
    )

    assert response.status_code == 400
    assert response.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
    assert response.json()["detail"]["error"] == "INVALID_FILE_TYPE"


def test_reject_spoofed_magic_bytes(client):
    fake_jpg = b"MZ\x90\x00\x03\x00\x00\x00esto-no-es-un-jpeg"
    response = client.post(
        "/api/extract",
        files={"file": ("disfrazado.jpg", fake_jpg, "image/jpeg")},
        headers={"Origin": ALLOWED_ORIGIN},
    )

    assert response.status_code == 400
    assert response.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
    assert response.json()["detail"]["error"] == "INVALID_MAGIC_BYTES"


def test_reject_corrupt_and_truly_encrypted_pdf(client):
    corrupt_res = client.post(
        "/api/extract",
        files={"file": ("roto.pdf", b"%PDF-1.4 basura sin estructura%%EOF", "application/pdf")},
    )
    assert corrupt_res.status_code == 400
    assert corrupt_res.json()["detail"]["error"] == "INVALID_PDF_DATA"

    encrypted_pdf = _make_valid_pdf_bytes(encrypted=True)
    encrypted_res = client.post(
        "/api/extract",
        files={"file": ("protegido.pdf", encrypted_pdf, "application/pdf")},
    )
    assert encrypted_res.status_code == 400
    assert encrypted_res.json()["detail"]["error"] == "ENCRYPTED_PDF_NOT_SUPPORTED"


@pytest.mark.asyncio
async def test_reject_file_limit_content_length_and_streaming_413_with_cors():
    # 1. Supera max_file_size_bytes (5 MB) pero debajo de max_body_size_bytes
    near_limit = _make_valid_pdf_bytes() + (b"0" * (settings.max_file_size_bytes + 128))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        res_file = await ac.post(
            "/api/extract",
            files={"file": ("5mb_plus.pdf", near_limit, "application/pdf")},
            headers={"Origin": ALLOWED_ORIGIN},
        )
        assert res_file.status_code == 413
        assert res_file.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
        assert res_file.json()["detail"]["error"] == "FILE_TOO_LARGE"

        # 2. Rechazo inmediato por Content-Length > max_body_size_bytes
        huge_body = b"0" * (settings.max_body_size_bytes + 4096)
        res_cl = await ac.post(
            "/api/extract",
            content=huge_body,
            headers={
                "Origin": ALLOWED_ORIGIN,
                "Content-Type": "multipart/form-data; boundary=---test",
            },
        )
        assert res_cl.status_code == 413
        assert res_cl.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
        assert res_cl.json()["detail"]["error"] == "FILE_TOO_LARGE"

        # 3. Rechazo durante streaming multipart SIN cabecera Content-Length
        boundary = b"----DocScanStreamBoundary"

        async def chunked_multipart():
            yield (
                b"--"
                + boundary
                + b'\r\nContent-Disposition: form-data; name="file"; filename="big.bin"\r\n'
                + b"Content-Type: application/octet-stream\r\n\r\n"
            )
            chunk = b"A" * 65_536
            total_sent = 0
            while total_sent <= settings.max_body_size_bytes + 65_536:
                yield chunk
                total_sent += len(chunk)
            yield b"\r\n--" + boundary + b"--\r\n"

        res_stream = await ac.post(
            "/api/extract",
            content=chunked_multipart(),
            headers={
                "Origin": ALLOWED_ORIGIN,
                "Content-Type": f"multipart/form-data; boundary={boundary.decode()}",
            },
        )
        assert res_stream.status_code == 413
        assert res_stream.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
        assert res_stream.json()["detail"]["error"] == "FILE_TOO_LARGE"


def test_rate_limit_lru_eviction_and_429_with_cors(client):
    bounded_limiter = SlidingWindowRateLimiter(max_requests=1, window_seconds=60, max_keys=3)
    for idx in range(10):
        allowed, _ = bounded_limiter.check(f"203.0.113.{idx}")
        assert allowed is True
    assert bounded_limiter.active_keys_count <= 3

    strict_limiter = SlidingWindowRateLimiter(max_requests=1, window_seconds=60, max_keys=16)
    app.dependency_overrides[get_rate_limiter] = lambda: strict_limiter

    pdf_bytes = _make_valid_pdf_bytes()
    first = client.post(
        "/api/extract",
        files={"file": ("f1.pdf", pdf_bytes, "application/pdf")},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert first.status_code == 200

    second = client.post(
        "/api/extract",
        files={"file": ("f2.pdf", pdf_bytes, "application/pdf")},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert second.status_code == 429
    assert second.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
    assert "Retry-After" in second.headers
    assert second.json()["detail"]["error"] == "RATE_LIMIT_EXCEEDED"


def test_gemini_timeout_provider_safety_and_decimal_overflow_preserve_cors(client):
    pdf_bytes = _make_valid_pdf_bytes()

    app.dependency_overrides[get_document_extractor] = lambda: MockDocumentExtractorService(
        error=VisionTimeoutError("Tiempo límite excedido.")
    )
    res_timeout = client.post(
        "/api/extract",
        files={"file": ("f.pdf", pdf_bytes, "application/pdf")},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert res_timeout.status_code == 504
    assert res_timeout.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
    assert res_timeout.json()["detail"]["error"] == "VISION_TIMEOUT"

    app.dependency_overrides[get_document_extractor] = lambda: MockDocumentExtractorService(
        error=VisionProviderError("Fallo temporal.")
    )
    res_upstream = client.post(
        "/api/extract",
        files={"file": ("f.pdf", pdf_bytes, "application/pdf")},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert res_upstream.status_code == 502
    assert res_upstream.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
    assert res_upstream.json()["detail"]["error"] == "VISION_PROVIDER_ERROR"

    app.dependency_overrides[get_document_extractor] = lambda: MockDocumentExtractorService(
        error=VisionSafetyBlockError("Bloqueado por seguridad.")
    )
    res_safety = client.post(
        "/api/extract",
        files={"file": ("f.pdf", pdf_bytes, "application/pdf")},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert res_safety.status_code == 422
    assert res_safety.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
    assert res_safety.json()["detail"]["error"] == "CONTENT_SAFETY_BLOCKED"

    # Un número astronómico devuelto por el modelo se traduce a 502 saneado, nunca 500
    overflow_data = ExtractedData(
        merchant_name="Overflow S.A.S.",
        document_type=DocumentType.INVOICE,
        currency="COP",
        total_amount=Decimal("1e35"),
        items=[],
        confidence_score=0.5,
    )
    app.dependency_overrides[get_document_extractor] = lambda: MockDocumentExtractorService(
        result=overflow_data
    )
    res_overflow = client.post(
        "/api/extract",
        files={"file": ("f.pdf", pdf_bytes, "application/pdf")},
        headers={"Origin": ALLOWED_ORIGIN},
    )
    assert res_overflow.status_code == 502
    assert res_overflow.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
    assert res_overflow.json()["detail"]["error"] == "VISION_PROVIDER_ERROR"


def test_deterministic_verification_exclusive_no_items_and_zero_total_tax_anomaly():
    exclusive_invoice = ExtractedData(
        merchant_name="Proveedor Industrial S.A.S.",
        document_type=DocumentType.INVOICE,
        currency="cop",
        total_amount=Decimal("119000"),
        tax_amount=Decimal("19000"),
        items=[
            ReceiptItem(
                description="Sensor A",
                quantity=2.0,
                unit_price=Decimal("50000"),
                total_price=Decimal("100000"),
            )
        ],
        confidence_score=0.95,
    )
    normalized, verification = normalize_and_verify(exclusive_invoice)
    assert normalized.currency == "COP"
    assert verification.verification_performed is True
    assert verification.is_consistent is True
    assert verification.has_discrepancy is False
    assert verification.tax_mode == "exclusive"
    assert verification.expected_total == Decimal("119000.00")

    # Sin ítems: verification_performed debe ser False (no hubo suma independiente)
    no_items_doc = ExtractedData(
        merchant_name="Peaje Vial",
        document_type=DocumentType.TICKET,
        currency="COP",
        total_amount=Decimal("12500"),
        items=[],
        confidence_score=0.92,
    )
    _, no_items_ver = normalize_and_verify(no_items_doc)
    assert no_items_ver.tax_mode == "no_items"
    assert no_items_ver.verification_performed is False
    assert no_items_ver.has_discrepancy is False

    # Total cero con impuesto positivo debe marcar discrepancia incluso sin ítems
    zero_total_anomaly = ExtractedData(
        merchant_name="Recibo Anómalo",
        document_type=DocumentType.RECEIPT,
        currency="COP",
        total_amount=Decimal("0"),
        tax_amount=Decimal("5000"),
        items=[],
        confidence_score=0.60,
    )
    _, zero_ver = normalize_and_verify(zero_total_anomaly)
    assert zero_ver.has_discrepancy is True
    assert zero_ver.is_consistent is False
    assert zero_ver.tax_mode == "discrepancy"
    assert zero_ver.discrepancy_amount == Decimal("5000.00")
