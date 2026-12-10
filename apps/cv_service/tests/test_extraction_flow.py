from decimal import Decimal

import cv2
import numpy as np

from src.api.deps import get_document_extractor, get_rate_limiter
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


def _make_minimal_pdf_bytes() -> bytes:
    return b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< >>\n%%EOF\n"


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
    assert data["verification"]["is_consistent"] is True
    assert data["verification"]["has_discrepancy"] is False


def test_extract_valid_pdf_document(client, mock_extractor):
    pdf_bytes = _make_minimal_pdf_bytes()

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


def test_reject_corrupt_and_encrypted_pdf(client):
    corrupt_res = client.post(
        "/api/extract",
        files={"file": ("roto.pdf", b"%PDF-1.4 sin cierre", "application/pdf")},
    )
    assert corrupt_res.status_code == 400
    assert corrupt_res.json()["detail"]["error"] == "INVALID_PDF_DATA"

    encrypted_res = client.post(
        "/api/extract",
        files={"file": ("protegido.pdf", b"%PDF-1.4\n/Encrypt\n%%EOF", "application/pdf")},
    )
    assert encrypted_res.status_code == 400
    assert encrypted_res.json()["detail"]["error"] == "ENCRYPTED_PDF_NOT_SUPPORTED"


def test_reject_payload_too_large_preserves_cors(client):
    oversized = b"%PDF-1.4\n" + (b"0" * (5 * 1024 * 1024 + 100)) + b"\n%%EOF"
    response = client.post(
        "/api/extract",
        files={"file": ("grande.pdf", oversized, "application/pdf")},
        headers={"Origin": ALLOWED_ORIGIN},
    )

    assert response.status_code == 413
    assert response.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
    assert response.json()["detail"]["error"] == "FILE_TOO_LARGE"


def test_rate_limit_returns_429_with_cors(client):
    strict_limiter = SlidingWindowRateLimiter(max_requests=1, window_seconds=60)
    app.dependency_overrides[get_rate_limiter] = lambda: strict_limiter

    pdf_bytes = _make_minimal_pdf_bytes()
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


def test_gemini_timeout_provider_and_safety_errors_preserve_cors(client):
    pdf_bytes = _make_minimal_pdf_bytes()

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


def test_deterministic_verification_exclusive_tax_and_discrepancy():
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
    assert verification.is_consistent is True
    assert verification.has_discrepancy is False
    assert verification.tax_mode == "exclusive"
    assert verification.expected_total == Decimal("119000.00")

    discrepant_receipt = ExtractedData(
        merchant_name="Tienda X",
        document_type=DocumentType.RECEIPT,
        currency="COP",
        total_amount=Decimal("50000.00"),
        tax_amount=Decimal("0.00"),
        items=[
            ReceiptItem(
                description="Café",
                quantity=2.0,
                unit_price=Decimal("10000.00"),
                total_price=Decimal("25000.00"),
            ),
            ReceiptItem(
                description="Pan",
                quantity=1.0,
                unit_price=Decimal("20000.00"),
                total_price=Decimal("20000.00"),
            ),
        ],
        confidence_score=0.80,
    )
    _, disc_verification = normalize_and_verify(discrepant_receipt)
    assert disc_verification.is_consistent is False
    assert disc_verification.has_discrepancy is True
    assert disc_verification.discrepancy_amount == Decimal("5000.00")
    assert len(disc_verification.notes) >= 2
