"""Validación defensiva de binarios: magic bytes, dimensiones de cabecera y estructura PDF."""

from dataclasses import dataclass
import io
import struct

from pypdf import PdfReader
from pypdf.errors import FileNotDecryptedError, PdfReadError, PdfStreamError

IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
ALLOWED_MIME_TYPES = IMAGE_MIME_TYPES | frozenset({"application/pdf"})

_JPEG_SOF_MARKERS = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
)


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
    width: int | None = None
    height: int | None = None
    page_count: int | None = None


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


def parse_image_dimensions(raw_bytes: bytes, mime_type: str) -> tuple[int, int]:
    """
    Lee ancho y alto directamente de la cabecera binaria antes de decodificar píxeles
    con OpenCV para prevenir bombas de descompresión en memoria.
    """
    if mime_type == "image/png":
        if len(raw_bytes) < 24 or raw_bytes[12:16] != b"IHDR":
            raise FileValidationError(
                code="INVALID_IMAGE_DATA",
                message="Cabecera PNG IHDR inválida o truncada.",
                status_code=400,
            )
        width, height = struct.unpack(">II", raw_bytes[16:24])
        if width <= 0 or height <= 0:
            raise FileValidationError(
                code="INVALID_IMAGE_DATA",
                message="Dimensiones PNG inválidas.",
                status_code=400,
            )
        return width, height

    if mime_type == "image/webp":
        if len(raw_bytes) < 30:
            raise FileValidationError(
                code="INVALID_IMAGE_DATA",
                message="Cabecera WEBP truncada.",
                status_code=400,
            )
        chunk_type = raw_bytes[12:16]
        if chunk_type == b"VP8 ":
            if raw_bytes[23:26] != b"\x9d\x01\x2a":
                raise FileValidationError(
                    code="INVALID_IMAGE_DATA",
                    message="Frame WEBP VP8 inválido.",
                    status_code=400,
                )
            w_raw, h_raw = struct.unpack("<HH", raw_bytes[26:30])
            return w_raw & 0x3FFF, h_raw & 0x3FFF
        if chunk_type == b"VP8L":
            if raw_bytes[20] != 0x2F:
                raise FileValidationError(
                    code="INVALID_IMAGE_DATA",
                    message="Firma WEBP VP8L inválida.",
                    status_code=400,
                )
            bits = struct.unpack("<I", raw_bytes[21:25])[0]
            width = (bits & 0x3FFF) + 1
            height = ((bits >> 14) & 0x3FFF) + 1
            return width, height
        if chunk_type == b"VP8X":
            w_minus_1 = int.from_bytes(raw_bytes[24:27], "little")
            h_minus_1 = int.from_bytes(raw_bytes[27:30], "little")
            return w_minus_1 + 1, h_minus_1 + 1
        raise FileValidationError(
            code="INVALID_IMAGE_DATA",
            message="Variante WEBP desconocida o dañada.",
            status_code=400,
        )

    if mime_type == "image/jpeg":
        pos = 2
        total = len(raw_bytes)
        while pos < total:
            if raw_bytes[pos] != 0xFF:
                pos += 1
                continue
            while pos < total and raw_bytes[pos] == 0xFF:
                pos += 1
            if pos >= total:
                break
            marker = raw_bytes[pos]
            pos += 1
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if marker in (0xD9, 0xDA):
                break
            if pos + 2 > total:
                break
            seg_len = struct.unpack(">H", raw_bytes[pos : pos + 2])[0]
            if seg_len < 2 or pos + seg_len > total:
                break
            if marker in _JPEG_SOF_MARKERS:
                if seg_len < 7:
                    break
                height, width = struct.unpack(">HH", raw_bytes[pos + 3 : pos + 7])
                if width <= 0 or height <= 0:
                    raise FileValidationError(
                        code="INVALID_IMAGE_DATA",
                        message="Dimensiones JPEG inválidas.",
                        status_code=400,
                    )
                return width, height
            pos += seg_len

        raise FileValidationError(
            code="INVALID_IMAGE_DATA",
            message="No se encontró cabecera de dimensiones válida en la imagen JPEG.",
            status_code=400,
        )

    raise FileValidationError(
        code="INVALID_FILE_TYPE",
        message="Tipo de imagen no soportado.",
        status_code=400,
    )


def _validate_pdf_structure(raw_bytes: bytes, max_pages: int) -> int:
    """Valida estructura, cifrado real y número de páginas de un PDF con pypdf."""
    try:
        reader = PdfReader(io.BytesIO(raw_bytes), strict=False)
        if reader.is_encrypted:
            raise FileValidationError(
                code="ENCRYPTED_PDF_NOT_SUPPORTED",
                message="Los archivos PDF protegidos con contraseña o cifrados no están soportados.",
                status_code=400,
            )
        page_count = len(reader.pages)
    except FileValidationError:
        raise
    except FileNotDecryptedError as exc:
        raise FileValidationError(
            code="ENCRYPTED_PDF_NOT_SUPPORTED",
            message="Los archivos PDF protegidos con contraseña o cifrados no están soportados.",
            status_code=400,
        ) from exc
    except (PdfReadError, PdfStreamError, ValueError, KeyError, TypeError, OSError) as exc:
        raise FileValidationError(
            code="INVALID_PDF_DATA",
            message="El archivo PDF está incompleto, ilegible o dañado.",
            status_code=400,
        ) from exc

    if page_count <= 0:
        raise FileValidationError(
            code="INVALID_PDF_DATA",
            message="El archivo PDF no contiene páginas legibles.",
            status_code=400,
        )
    if page_count > max_pages:
        raise FileValidationError(
            code="PDF_TOO_MANY_PAGES",
            message=f"El documento PDF supera el máximo permitido de {max_pages} páginas.",
            status_code=413,
        )
    return page_count


def validate_uploaded_file(
    raw_bytes: bytes,
    declared_content_type: str | None,
    max_bytes: int,
    max_image_side: int = 8192,
    max_image_pixels: int = 25_000_000,
    max_pdf_pages: int = 20,
) -> ValidatedFile:
    """Valida tamaño, Content-Type, magic bytes y cotas de descompresión de imagen o PDF."""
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

    if detected_mime == "application/pdf":
        page_count = _validate_pdf_structure(raw_bytes, max_pages=max_pdf_pages)
        return ValidatedFile(
            raw_bytes=raw_bytes,
            detected_mime=detected_mime,
            is_pdf=True,
            size_bytes=size,
            page_count=page_count,
        )

    width, height = parse_image_dimensions(raw_bytes, detected_mime)
    if (
        width > max_image_side
        or height > max_image_side
        or (width * height) > max_image_pixels
    ):
        raise FileValidationError(
            code="IMAGE_DIMENSIONS_EXCEEDED",
            message=(
                f"La resolución de la imagen ({width}x{height}) supera el límite seguro "
                f"de {max_image_pixels // 1_000_000} MP o {max_image_side}px por lado."
            ),
            status_code=413,
        )

    return ValidatedFile(
        raw_bytes=raw_bytes,
        detected_mime=detected_mime,
        is_pdf=False,
        size_bytes=size,
        width=width,
        height=height,
    )
