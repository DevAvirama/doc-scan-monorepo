"""Validación defensiva de binarios mediante magic bytes reales y límites de tamaño."""

from dataclasses import dataclass

IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
ALLOWED_MIME_TYPES = IMAGE_MIME_TYPES | frozenset({"application/pdf"})


class FileValidationError(Exception):
    """Error de validación de archivo de entrada mapeable a HTTP 400 o 413."""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class ValidatedFile:
    raw_bytes: bytes
    detected_mime: str
    is_pdf: bool
    size_bytes: int


def detect_magic_mime(raw_bytes: bytes) -> str | None:
    """Detecta el formato real inspeccionando las cabeceras binarias (magic bytes)."""
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    if raw_bytes.startswith(b"%PDF-"):
        return "application/pdf"
    return None


def validate_uploaded_file(
    raw_bytes: bytes,
    declared_content_type: str | None,
    max_bytes: int,
) -> ValidatedFile:
    """Valida tamaño, Content-Type declarado y magic bytes reales del binario recibido."""
    size = len(raw_bytes)
    if size == 0:
        raise FileValidationError(
            code="EMPTY_FILE",
            message="El archivo recibido está vacío.",
            status_code=400,
        )

    if size > max_bytes:
        max_mb = max_bytes // (1024 * 1024)
        raise FileValidationError(
            code="FILE_TOO_LARGE",
            message=f"El archivo supera el límite máximo permitido de {max_mb} MB.",
            status_code=413,
        )

    normalized_declared = (declared_content_type or "").split(";")[0].strip().lower()
    if (
        normalized_declared
        and normalized_declared != "application/octet-stream"
        and normalized_declared not in ALLOWED_MIME_TYPES
    ):
        raise FileValidationError(
            code="INVALID_FILE_TYPE",
            message="Formato no soportado. Envía una imagen JPEG, PNG, WEBP o un documento PDF.",
            status_code=400,
        )

    detected_mime = detect_magic_mime(raw_bytes)
    if detected_mime is None:
        raise FileValidationError(
            code="INVALID_MAGIC_BYTES",
            message="El contenido binario del archivo no corresponde a un JPEG, PNG, WEBP o PDF válido.",
            status_code=400,
        )

    is_pdf = detected_mime == "application/pdf"
    if is_pdf:
        if b"%%EOF" not in raw_bytes:
            raise FileValidationError(
                code="INVALID_PDF_DATA",
                message="El archivo PDF está incompleto o dañado (sin marcador %%EOF).",
                status_code=400,
            )
        if b"/Encrypt" in raw_bytes:
            raise FileValidationError(
                code="ENCRYPTED_PDF_NOT_SUPPORTED",
                message="Los archivos PDF protegidos con contraseña o cifrados no están soportados.",
                status_code=400,
            )

    return ValidatedFile(
        raw_bytes=raw_bytes,
        detected_mime=detected_mime,
        is_pdf=is_pdf,
        size_bytes=size,
    )
