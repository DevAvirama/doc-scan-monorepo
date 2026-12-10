"""Servicio asíncrono de extracción multimodal con Gemini API y Structured Outputs."""

import asyncio
import logging

from google import genai
from google.genai import types

from src.core.logging_utils import log_event
from src.domain.schemas import ExtractedData

SAFETY_BLOCK_REASONS = frozenset(
    {
        "SAFETY",
        "RECITATION",
        "BLOCKLIST",
        "PROHIBITED_CONTENT",
        "SPII",
        "MODEL_ARMOR",
    }
)

EXTRACTION_PROMPT = (
    "Analiza con rigor el documento comercial adjunto (recibo, ticket o factura en imagen o PDF). "
    "Extrae cada campo estructurado asegurando que los importes numéricos coincidan exactamente "
    "con los valores impresos. Usa código ISO 4217 de 3 letras para la moneda (ej. COP, USD) y "
    "formato YYYY-MM-DD para la fecha cuando sea visible. Si un campo opcional no existe, déjalo en null."
)


class VisionProviderError(Exception):
    """Fallo transitorio o respuesta inválida del proveedor multimodal (HTTP 502)."""


class VisionTimeoutError(Exception):
    """El motor multimodal excedió el tiempo máximo permitido (HTTP 504)."""


class VisionSafetyBlockError(Exception):
    """El contenido fue bloqueado por políticas de seguridad del modelo (HTTP 422)."""


class DocumentExtractorService:
    def __init__(
        self,
        api_key: str,
        model_name: str = "gemini-3.5-flash-lite",
        timeout_seconds: float = 22.0,
        max_output_tokens: int = 1200,
    ) -> None:
        self.api_key = api_key
        self.model_name = model_name
        self.timeout_seconds = timeout_seconds
        self.max_output_tokens = max_output_tokens
        self._client: genai.Client | None = None

    @property
    def client(self) -> genai.Client:
        """Inicializa el cliente de Gemini bajo demanda con timeout del SDK en milisegundos."""
        if not self.api_key:
            raise VisionProviderError("Servicio de extracción no configurado.")
        if self._client is None:
            timeout_ms = int(self.timeout_seconds * 1000)
            self._client = genai.Client(
                api_key=self.api_key,
                http_options=types.HttpOptions(timeout=timeout_ms),
            )
        return self._client

    async def extract(
        self, payload_bytes: bytes, mime_type: str = "image/jpeg"
    ) -> ExtractedData:
        try:
            async with asyncio.timeout(self.timeout_seconds):
                response = await self.client.aio.models.generate_content(
                    model=self.model_name,
                    contents=[
                        types.Part.from_bytes(data=payload_bytes, mime_type=mime_type),
                        EXTRACTION_PROMPT,
                    ],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=ExtractedData,
                        temperature=0.1,
                        max_output_tokens=self.max_output_tokens,
                    ),
                )
        except TimeoutError as exc:
            log_event(
                "gemini_extract_timeout",
                level=logging.WARNING,
                model=self.model_name,
                media_type=mime_type,
                timeout_s=self.timeout_seconds,
            )
            raise VisionTimeoutError(
                "La extracción del documento excedió el tiempo límite. Intenta nuevamente."
            ) from exc
        except VisionProviderError:
            raise
        except Exception as exc:
            log_event(
                "gemini_extract_upstream_error",
                level=logging.WARNING,
                model=self.model_name,
                media_type=mime_type,
                error_type=type(exc).__name__,
            )
            raise VisionProviderError(
                "El motor de extracción multimodal no está disponible temporalmente. Intenta nuevamente."
            ) from exc

        # 1. Revisar bloqueos de seguridad antes de leer el payload
        if response.prompt_feedback and response.prompt_feedback.block_reason:
            raise VisionSafetyBlockError(
                "El documento no pudo procesarse por políticas de seguridad."
            )

        candidates = response.candidates or []
        if candidates:
            finish_reason = candidates[0].finish_reason
            reason_name = getattr(finish_reason, "name", str(finish_reason or ""))
            if reason_name in SAFETY_BLOCK_REASONS:
                raise VisionSafetyBlockError(
                    "El documento no pudo procesarse por políticas de seguridad."
                )

        # 2. Validar salida estructurada
        if isinstance(response.parsed, ExtractedData):
            return response.parsed

        if response.text and response.text.strip():
            try:
                return ExtractedData.model_validate_json(response.text)
            except Exception as exc:
                log_event(
                    "gemini_extract_invalid_json",
                    level=logging.WARNING,
                    model=self.model_name,
                    media_type=mime_type,
                )
                raise VisionProviderError(
                    "El motor de extracción devolvió una estructura inválida. Intenta nuevamente."
                ) from exc

        raise VisionProviderError(
            "El motor de extracción devolvió una respuesta vacía. Intenta nuevamente."
        )
