"""Stateless, signed sync tokens.

A subtitle URL must carry enough context for the server to create a job when
the player finally selects it. Keeping this in a signed token avoids writing one
database row for every subtitle candidate every time a list is opened.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any

_MAX_PAYLOAD = 8192


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _signature(body: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()[:24]


def encode_payload(payload: dict[str, Any], secret: str) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    body = _b64encode(raw)
    return f"{body}.{_signature(body, secret)}"


def decode_payload(value: str, secret: str) -> dict[str, Any] | None:
    if not value or "." not in value or len(value) > 12000:
        return None
    body, _, signature = value.rpartition(".")
    if not body or not signature:
        return None
    expected = _signature(body, secret)
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        raw = _b64decode(body)
    except Exception:
        return None
    if len(raw) > _MAX_PAYLOAD:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None
