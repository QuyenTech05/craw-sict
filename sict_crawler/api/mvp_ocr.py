"""OCR và xử lý ảnh nhẹ sau truy xuất, bật qua MVP_OCR_POLICY.

Kết quả OCR từ ảnh người dùng là đầu vào bổ trợ, không được tính là nguồn SICT.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import io
import logging
import math
import os
import re
from urllib.parse import urlsplit

import httpx
from PIL import Image, ImageFilter, ImageOps
from starlette.concurrency import run_in_threadpool

from sict_crawler.core.text import fold
from sict_crawler.model.schemas import QueryIn, Source


_LOG = logging.getLogger(__name__)
_MAX_IMAGE_BYTES = 3 * 1024 * 1024
_MAX_PIXELS = 4_000_000
_OCR_TIMEOUT = 18.0
_MIN_CONFIDENCE = 60
_READ_TEXT = re.compile(
    r"\b(?:ocr|doc chu|doc noi dung|trich xuat chu|van ban|chu gi|ghi gi|viet gi|"
    r"read text|extract text|what does .* say)\b",
)
_IMAGE_TARGET = re.compile(r"\b(?:(?<!tieng )anh(?! huong)|hinh anh|trong hinh|hinh nay|"
                           r"poster|infographic|bieu do|screenshot|image|chart)\b")
_IMAGE_DETAIL = re.compile(r"\b(?:(?:ghi|viet|in) (?:ngay|gio|dia diem|so|chu)|"
                           r"(?:ngay|gio) (?:nao|may)|dia diem o dau|cot nao (?:cao|thap))\b")
_WORD = re.compile(r"[a-z0-9]+")


def _asks_to_read_image(q: QueryIn) -> bool:
    question = fold(q.question)
    target = bool(q.image or _IMAGE_TARGET.search(question))
    return target and bool(_READ_TEXT.search(question) or _IMAGE_DETAIL.search(question))


def _should_ocr(q: QueryIn, result: dict) -> bool:
    policy = os.getenv("MVP_OCR_POLICY", "off").strip().lower()
    if policy not in ("weak", "always") or result.get("oos"):
        return False
    return _asks_to_read_image(q) or bool(q.image and (policy == "always" or not result.get("sufficient", False)))


def _is_sict_source(source: Source) -> bool:
    try:
        url = urlsplit(source.parent_url or source.url)
        return url.scheme in ("http", "https") and url.hostname == "sict.haui.edu.vn"
    except ValueError:
        return False


async def _load_source_image(key: str) -> bytes | None:
    from sqlalchemy import select

    from sict_crawler.model.orm import Media
    from sict_crawler.repository import db, storage

    async with db.get_session() as session:
        path = await session.scalar(select(Media.s3_key).where(Media.sha256 == key, Media.kind == "image"))
    if not path:
        return None

    def read():
        return storage.Storage().get_media(path, max_bytes=_MAX_IMAGE_BYTES)

    return await asyncio.to_thread(read)


def _enhance_image(data: bytes) -> bytes:
    """Tăng tương phản và nét, giữ màu để còn có thể tìm lại bằng vector ảnh."""
    with Image.open(io.BytesIO(data)) as original:
        if original.width * original.height > 20_000_000:
            raise ValueError("Ảnh vượt quá 20 megapixel")
        scale = min(2.0, max(1.0, 1000 / min(original.size)),
                    math.sqrt(_MAX_PIXELS / math.prod(original.size)), 4096 / max(original.size))
        if scale < 1:
            original.thumbnail(tuple(max(1, int(side * scale)) for side in original.size), Image.Resampling.LANCZOS)
        image = ImageOps.exif_transpose(original).convert("RGB")
    if scale > 1:
        image = image.resize(tuple(int(side * scale) for side in image.size), Image.Resampling.LANCZOS)
    image = ImageOps.autocontrast(image, cutoff=1).filter(ImageFilter.UnsharpMask(radius=1, percent=80, threshold=3))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=90)
    return out.getvalue()


async def _recognize(client: httpx.AsyncClient, url: str, token: str, encoded: str, deadline: float) -> dict:
    try:
        response = await asyncio.wait_for(
            client.post(url, json={"image_base64": encoded}, headers={"Authorization": f"Bearer {token}"}),
            timeout=deadline - asyncio.get_running_loop().time(),
        )
        response.raise_for_status()
        body = response.json()
    except (asyncio.TimeoutError, httpx.TimeoutException):
        return {"status": "unavailable", "reason": "timeout"}
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in {400, 415, 422}:
            return {"status": "skipped", "reason": "invalid_image"}
        if status == 413:
            return {"status": "skipped", "reason": "image_too_large"}
        return {"status": "unavailable", "reason": "timeout" if status == 504 else "ocr_service"}
    except (httpx.HTTPError, ValueError) as exc:
        _LOG.warning("OCR ảnh thất bại: %s", type(exc).__name__)
        return {"status": "unavailable", "reason": "ocr_service"}
    if not isinstance(body, dict):
        return {"status": "unavailable", "reason": "ocr_service"}
    text = body.get("text")
    if not isinstance(text, str) or not any(char.isalnum() for char in text):
        return {"status": "empty"}
    confidence = body.get("confidence")
    weak = confidence is not None and (not isinstance(confidence, (int, float)) or not _MIN_CONFIDENCE <= confidence <= 100)
    return {"status": "unclear" if weak else "ok", "text": text.strip()[:2048], "language": body.get("language")}


def _has_sict_evidence(result: dict) -> bool:
    sources = result.get("text", []) + result.get("media", [])
    return bool(result.get("sufficient") and not result.get("oos") and sources and result.get("context")
                and all(_is_sict_source(source) for source in sources))


def _unverified_result(result: dict, supplemental: str, ocr: dict) -> dict:
    if _has_sict_evidence(result):
        return {**result, "context": result["context"] + "\n\n" + supplemental, "ocr": ocr}
    return {**result, "text": [], "media": [], "sufficient": False,
            "context": supplemental, "ocr": ocr}


def _corroborates(text: str, sources: list) -> bool:
    # Một dòng OCR phải xuất hiện trong chính nguồn chữ, tránh nhận nhầm bài chỉ cùng chủ đề.
    lines = [_WORD.findall(line) for line in re.split(r"[\n|]+", fold(text))]
    phrases = [f" {' '.join(words)} " for words in lines if len(words) >= 2]
    bodies = [f" {' '.join(_WORD.findall(fold(' '.join((s.title, s.content or s.excerpt)))))} " for s in sources]
    return any(phrase in body for body in bodies for phrase in phrases)


async def _retry_search(q: QueryIn, original: bytes, text: str = "", image: str | None = None) -> dict | None:
    from sict_crawler.service.embedding.embedder import query_embedding_budget
    from sict_crawler.service.retrieval import agent, retriever

    def search():
        question = f"{q.question.strip()}\n{text}".strip()
        scope = hashlib.sha256(original + b"\x00" + text.encode()).hexdigest()
        token = retriever.OCR_CACHE_SCOPE.set(scope)
        try:
            with query_embedding_budget():
                return agent.run(question, q.top_k, image, q.filters)
        finally:
            retriever.OCR_CACHE_SCOPE.reset(token)

    try:
        return await run_in_threadpool(search)
    except Exception as exc:
        _LOG.warning("Tìm lại nguồn sau OCR thất bại: %s", type(exc).__name__)
        return None


def _failure(result: dict, status: str, reason: str | None = None) -> dict:
    notes = {
        "timeout": "OCR hết thời gian chờ nên chưa xác nhận được chữ trong ảnh.",
        "ocr_service": "Dịch vụ OCR tạm thời không sẵn sàng để đọc chữ trong ảnh.",
        "not_configured": "OCR chưa sẵn sàng để đọc chữ trong ảnh.",
        "image_too_large": "Ảnh vượt giới hạn dung lượng xử lý OCR.",
        "invalid_image": "Không thể đọc tệp ảnh để nhận dạng chữ.",
        "source_unavailable": "Chưa lấy được ảnh nguồn để đọc chữ.",
    }
    ocr = {"status": status, "note": notes.get(reason, "Chưa đọc được chữ đủ rõ trong ảnh để xác nhận chi tiết.")}
    if reason:
        ocr["reason"] = reason
    return {**result, "ocr": ocr}


async def add_query_ocr(q: QueryIn, result: dict) -> dict:
    """Đọc chữ, thử làm rõ ảnh, rồi tìm lại tối đa một lần nếu bằng chứng còn yếu."""
    if not _should_ocr(q, result):
        return result

    url = os.getenv("MVP_OCR_URL", "").strip()
    token = os.getenv("MVP_OCR_TOKEN", "")
    if not url.startswith("https://") or not token:
        return _failure(result, "unavailable", "not_configured")

    deadline = asyncio.get_running_loop().time() + _OCR_TIMEOUT
    source_no = None
    if q.image:
        try:
            encoded = q.image
            if len(encoded) > (_MAX_IMAGE_BYTES + 2) // 3 * 4:
                return _failure(result, "skipped", "image_too_large")
            image_bytes = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return _failure(result, "skipped", "invalid_image")
    else:
        match = next(((i, s.media_key) for i, s in enumerate(result["media"], len(result["text"]) + 1)
                      if s.kind == "image" and re.fullmatch(r"[0-9a-f]{64}", s.media_key or "")
                      and _is_sict_source(s)), None)
        if match is None:
            return _failure(result, "skipped", "source_unavailable")
        source_no, key = match
        try:
            image_bytes = await asyncio.wait_for(_load_source_image(key), deadline - asyncio.get_running_loop().time())
        except asyncio.TimeoutError:
            return _failure(result, "unavailable", "timeout")
        except Exception as exc:
            _LOG.warning("Không đọc được ảnh nguồn: %s", type(exc).__name__)
            return _failure(result, "unavailable", "source_unavailable")
        if not image_bytes:
            return _failure(result, "skipped", "source_unavailable")
    if len(image_bytes) > _MAX_IMAGE_BYTES:
        return _failure(result, "skipped", "image_too_large")

    encoded = base64.b64encode(image_bytes).decode("ascii")
    enhanced = None
    async with httpx.AsyncClient(timeout=httpx.Timeout(_OCR_TIMEOUT)) as client:
        read = await _recognize(client, url, token, encoded, deadline)
        if read["status"] in {"empty", "unclear"} or read.get("reason") == "invalid_image":
            try:
                data = await asyncio.wait_for(asyncio.to_thread(_enhance_image, image_bytes),
                                              deadline - asyncio.get_running_loop().time())
            except asyncio.TimeoutError:
                return _failure(result, "unavailable", "timeout")
            except (OSError, ValueError, Image.DecompressionBombError):
                return _failure(result, "skipped", "invalid_image")
            if len(data) > _MAX_IMAGE_BYTES:
                return _failure(result, "skipped", "image_too_large")
            enhanced = base64.b64encode(data).decode("ascii")
            read = await _recognize(client, url, token, enhanced, deadline)

    if read["status"] != "ok":
        if enhanced and q.image and not result.get("sufficient"):
            found = await _retry_search(q, image_bytes, image=enhanced)
            if found and _has_sict_evidence(found) and any(s.via == "i2i" for s in found["media"]):
                note = "Tìm được ảnh SICT tương tự, nhưng chưa xác nhận được hai ảnh có cùng nội dung."
                related = _failure({**found, "sufficient": False, "context": f"{note}\n\n{found['context']}"},
                                   read["status"], read.get("reason"))
                related["ocr"]["note"] += " " + note
                return related
        return _failure(result, read["status"], read.get("reason"))

    text = read["text"]
    if source_no is not None:
        ocr = {"status": "ok", "text": text, "language": read.get("language"),
               "source_verified": True, "source_no": source_no}
        context = f"{result['context']}\n\n[{source_no}] Chữ đọc lại từ ảnh nguồn (OCR, có thể sai): {text}"
        return {**result, "context": context, "ocr": ocr}
    supplemental = "[Chữ OCR từ ảnh người dùng, chưa được xác minh trên SICT]\n" + text
    has_source = _has_sict_evidence(result)
    grounded = result
    if not has_source or (_asks_to_read_image(q) and not _corroborates(text, result["text"])):
        grounded = await _retry_search(q, image_bytes, text=text)
    verified = bool(grounded and _has_sict_evidence(grounded) and _corroborates(text, grounded["text"]))
    ocr = {"status": "ok" if verified else "unverified", "text": text,
           "language": read.get("language"), "source_verified": verified}
    if verified:
        return {**grounded, "image_status": result.get("image_status", "none"),
                "inputs": result.get("inputs", ["image"]),
                "context": grounded["context"] + "\n\n" + supplemental, "ocr": ocr}
    if grounded is None:
        ocr["reason"] = "retrieval_unavailable"
    ocr["note"] = "Đã đọc được chữ trong ảnh, nhưng chưa xác minh được nội dung đó với nguồn SICT."
    return _unverified_result(result, supplemental, ocr)
