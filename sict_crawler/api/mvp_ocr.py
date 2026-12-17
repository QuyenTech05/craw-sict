"""Đọc chữ từ ảnh đầu vào trước lượt truy xuất duy nhất của API."""
from __future__ import annotations

import base64
import binascii
import logging
import os
import re

import httpx

from sict_crawler.core.text import fold
from sict_crawler.model.schemas import QueryIn

_LOG = logging.getLogger(__name__)
_MAX_IMAGE_BYTES = 3 * 1024 * 1024
_READ_TEXT = re.compile(
    r"\b(?:ocr|doc chu|doc noi dung|trich xuat chu|chu gi|ghi gi|viet gi|"
    r"noi dung (?:trong|tren) anh|read text|extract text|what does .* say)\b"
)


async def read_query_ocr(q: QueryIn) -> dict | None:
    """Chỉ gọi dịch vụ đã cấu hình khi truy vấn ảnh yêu cầu đọc chữ."""
    if (not q.image or os.getenv("MVP_OCR_POLICY", "off").strip().lower() not in {"weak", "always"}
            or not _READ_TEXT.search(fold(q.question))):
        return None

    url = os.getenv("MVP_OCR_URL", "").strip()
    token = os.getenv("MVP_OCR_TOKEN", "")
    if not url.startswith("https://") or not token:
        return None

    try:
        if len(q.image) > (_MAX_IMAGE_BYTES + 2) // 3 * 4:
            return {"status": "skipped", "reason": "image_too_large"}
        if len(base64.b64decode(q.image, validate=True)) > _MAX_IMAGE_BYTES:
            return {"status": "skipped", "reason": "image_too_large"}
    except (binascii.Error, ValueError):
        return {"status": "skipped", "reason": "invalid_image"}

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(18.0)) as client:
            response = await client.post(url, json={"image_base64": q.image},
                                         headers={"Authorization": f"Bearer {token}"})
            response.raise_for_status()
            body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        _LOG.warning("OCR truy vấn không sẵn sàng: %s", type(exc).__name__)
        return {"status": "unavailable"}

    if not isinstance(body, dict):
        return {"status": "unavailable"}
    text = body.get("text")
    if not isinstance(text, str) or not any(c.isalnum() for c in text):
        return {"status": "empty"}
    return {"status": "unverified", "text": text.strip()[:2048],
            "language": body.get("language"), "source_verified": False}
