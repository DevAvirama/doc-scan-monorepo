from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from src.api.deps import get_document_extractor, get_rate_limiter
from src.core.security import SlidingWindowRateLimiter
from src.domain.schemas import DocumentType, ExtractedData, ReceiptItem
from src.main import app
from src.services.extractor import DocumentExtractorService


class MockDocumentExtractorService(DocumentExtractorService):
    def __init__(self, result: ExtractedData | None = None, error: Exception | None = None):
        super().__init__(api_key="mock_key_for_testing")
        self._result = result
        self._error = error
        self.last_mime_type: str | None = None

    async def extract(
        self, payload_bytes: bytes, mime_type: str = "image/jpeg"
    ) -> ExtractedData:
        self.last_mime_type = mime_type
        if self._error is not None:
            raise self._error
        if self._result is not None:
            return self._result
        return ExtractedData(
            merchant_name="Comercio de Prueba S.A.S.",
            document_type=DocumentType.RECEIPT,
            tax_id="900.123.456-7",
            date="2026-09-29",
            currency="COP",
            total_amount=Decimal("45000.00"),
            tax_amount=Decimal("7185.00"),
            items=[
                ReceiptItem(
                    description="Producto Test A",
                    quantity=1.0,
                    unit_price=Decimal("45000.00"),
                    total_price=Decimal("45000.00"),
                )
            ],
            confidence_score=0.98,
        )


@pytest.fixture
def mock_extractor():
    return MockDocumentExtractorService()


@pytest.fixture
def test_rate_limiter():
    return SlidingWindowRateLimiter(max_requests=20, window_seconds=60)


@pytest.fixture
def client(mock_extractor, test_rate_limiter):
    app.dependency_overrides[get_document_extractor] = lambda: mock_extractor
    app.dependency_overrides[get_rate_limiter] = lambda: test_rate_limiter

    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client

    app.dependency_overrides.clear()
