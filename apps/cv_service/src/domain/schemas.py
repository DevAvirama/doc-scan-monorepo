from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DocumentType(StrEnum):
    RECEIPT = "RECEIPT"
    INVOICE = "INVOICE"
    TICKET = "TICKET"
    UNKNOWN = "UNKNOWN"


class QualityMetrics(BaseModel):
    model_config = ConfigDict(frozen=True)

    is_blurry: bool = Field(
        ..., description="Indica si la imagen no cumple con el umbral de nitidez"
    )
    blur_score: float = Field(
        ..., ge=0.0, description="Varianza del Laplaciano calculada por el procesador visual"
    )
    media_type: str = Field(
        default="image/jpeg",
        description="Tipo MIME real detectado mediante magic bytes",
    )
    blur_check_applicable: bool = Field(
        default=True,
        description="Indica si el análisis de nitidez OpenCV aplica al documento (False para PDF)",
    )


class ReceiptItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    description: str = Field(..., min_length=1, description="Descripción del producto")
    quantity: float = Field(default=1.0, ge=0, description="Cantidad de unidades")
    unit_price: Decimal = Field(..., ge=0, description="Precio unitario")
    total_price: Decimal = Field(..., ge=0, description="Precio total del ítem")


class ExtractedData(BaseModel):
    merchant_name: str = Field(..., min_length=1, description="Nombre del comercio o emisor")
    document_type: DocumentType = Field(default=DocumentType.RECEIPT)
    tax_id: str | None = Field(default=None, description="Identificador tributario (NIT/RUT)")
    date: str | None = Field(default=None, description="Fecha detectada en formato YYYY-MM-DD")
    currency: str = Field(default="COP", min_length=3, max_length=3, description="Código ISO 4217")
    total_amount: Decimal = Field(..., ge=0, description="Importe total de la compra")
    tax_amount: Decimal | None = Field(
        default=None, ge=0, description="Total de impuestos discriminados"
    )
    items: list[ReceiptItem] = Field(default_factory=list, description="Listado detallado de ítems")
    confidence_score: float = Field(
        ..., ge=0.0, le=1.0, description="Puntuación de confianza (0.0 a 1.0)"
    )


class ArithmeticVerification(BaseModel):
    model_config = ConfigDict(frozen=True)

    verification_performed: bool = Field(
        default=True,
        description="False cuando el documento no trae ítems desglosados para contrastar suma independiente",
    )
    is_consistent: bool = Field(
        ..., description="True si los subtotales, impuestos y total cuadran dentro de tolerancia"
    )
    has_discrepancy: bool = Field(
        ..., description="Bandera explícita de discrepancia aritmética detectada post-LLM"
    )
    items_subtotal: Decimal = Field(..., ge=0, description="Suma determinista de total_price de ítems")
    tax_amount: Decimal = Field(..., ge=0, description="Impuesto normalizado a Decimal(0.01)")
    reported_total: Decimal = Field(..., ge=0, description="Total extraído del documento")
    expected_total: Decimal = Field(
        ..., ge=0, description="Total esperado más cercano según el modo tributario"
    )
    discrepancy_amount: Decimal = Field(
        ..., ge=0, description="Diferencia absoluta entre total reportado y esperado"
    )
    tolerance: Decimal = Field(..., ge=0, description="Tolerancia de redondeo aplicada")
    tax_mode: Literal["inclusive_or_zero", "exclusive", "no_items", "discrepancy"] = Field(
        ..., description="Modelo aritmético que mejor explica el documento"
    )
    notes: list[str] = Field(
        default_factory=list, description="Observaciones deterministas de discrepancias detectadas"
    )


class ExtractionResponse(BaseModel):
    status: str = Field(default="success")
    processing_time_ms: float = Field(
        ..., ge=0.0, description="Tiempo total de procesamiento en milisegundos"
    )
    quality_metrics: QualityMetrics
    extracted_data: ExtractedData | None = None
    verification: ArithmeticVerification | None = None
