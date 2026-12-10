"""Logging estructurado en JSON para Cloud Logging sin datos personales (PII)."""

import json
import logging
from typing import Any

logger = logging.getLogger("doc_scan_api")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
logger.setLevel(logging.INFO)
logger.propagate = False


def log_event(event: str, level: int = logging.INFO, **fields: Any) -> None:
    """Emite un evento estructurado en JSON. Nunca pasar nombres, NITs, ítems ni secretos."""
    payload = {
        "severity": logging.getLevelName(level),
        "event": event,
        **fields,
    }
    logger.log(level, json.dumps(payload, ensure_ascii=False, default=str))
