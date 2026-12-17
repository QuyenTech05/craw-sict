"""OCR truy vấn chạy trước retrieval, giữ ảnh đầu vào và degrade khi dịch vụ lỗi."""
import asyncio
import base64
import io
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from sict_crawler.api import mvp_ocr, routes
from sict_crawler.core.config import get_settings
from sict_crawler.model.schemas import QueryIn, Source
from sict_crawler.repository import cache
from sict_crawler.service.retrieval import retriever, router, vlm


with io.BytesIO() as buffer:
    Image.new("RGB", (2, 2)).save(buffer, format="PNG")
    IMAGE = base64.b64encode(buffer.getvalue()).decode()


@pytest.fixture
def ocr_http(monkeypatch):
    monkeypatch.setenv("MVP_OCR_POLICY", "weak")
    monkeypatch.setenv("MVP_OCR_URL", "https://demo.example/api/ocr")
    monkeypatch.setenv("MVP_OCR_TOKEN", "key")
    original = httpx.AsyncClient

    def install(handler):
        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(mvp_ocr.httpx, "AsyncClient",
                            lambda **kwargs: original(transport=transport, **kwargs))
    return install


def test_ocr_skips_unrequested_and_default_off(monkeypatch, ocr_http):
    ocr_http(lambda request: pytest.fail("OCR chưa được yêu cầu"))
    assert asyncio.run(mvp_ocr.read_query_ocr(QueryIn(question="Ai trong ảnh?", image=IMAGE))) is None
    assert asyncio.run(mvp_ocr.read_query_ocr(QueryIn(image=IMAGE))) is None
    monkeypatch.delenv("MVP_OCR_POLICY")
    assert asyncio.run(mvp_ocr.read_query_ocr(QueryIn(question="Đọc chữ", image=IMAGE))) is None


@pytest.mark.parametrize(("body", "status"), [
    ({"text": "   "}, "empty"), ([], "unavailable"), ({"text": "..."}, "empty"),
])
def test_ocr_bad_or_empty_response(ocr_http, body, status):
    ocr_http(lambda request: httpx.Response(200, json=body))
    result = asyncio.run(mvp_ocr.read_query_ocr(QueryIn(question="Đọc chữ", image=IMAGE)))
    assert result == {"status": status}


def test_ocr_failure_is_reported(ocr_http):
    ocr_http(lambda request: httpx.Response(503))
    result = asyncio.run(mvp_ocr.read_query_ocr(QueryIn(question="Đọc chữ", image=IMAGE)))
    assert result == {"status": "unavailable"}


@pytest.mark.parametrize("has_source", [True, False])
def test_ocr_precedes_single_multimodal_retrieval(monkeypatch, ocr_http, has_source):
    calls = []
    monkeypatch.setattr(cache, "get", lambda *a: None)
    monkeypatch.setattr(cache, "put", lambda *a: None)
    monkeypatch.setattr(get_settings().llm, "answer_with_image", True)

    def read(request):
        calls.append("ocr")
        assert request.headers["authorization"] == "Bearer key"
        assert json.loads(request.content) == {"image_base64": IMAGE}
        return httpx.Response(200, json={"text": "Hội thảo AI", "language": "vie+eng"})

    ocr_http(read)
    source = Source(url="https://sict.haui.edu.vn/vn/tin-tuc/hoi-thao", title="Hội thảo AI",
                    kind="text", score=.9, cosine=.9, content="Hội thảo AI được tổ chức tại SICT.")

    def search(question, top_k, image, filters, *, ocr_text):
        calls.append("retrieval")
        assert question == "Đọc chữ trong ảnh" and image == IMAGE
        assert top_k == 5 and filters == {"year_from": 2025}
        assert ocr_text == "Hội thảo AI"
        return ([source] if has_source else [], [],
                router.Route(media="optional", inputs=["text", "image"], image_status="ok"))

    def answer(question, context, image, *, state):
        calls.append("answer")
        assert image is None and "chưa được xác minh trên SICT" in context
        state.update(finish="done")
        yield "Chữ trên ảnh là Hội thảo AI." + (" [1]" if has_source else "")

    monkeypatch.setattr(retriever, "retrieve", search)
    monkeypatch.setattr(vlm, "stream_answer", answer)
    client = TestClient(routes.app)
    payload = {"question": "Đọc chữ trong ảnh", "image": IMAGE, "top_k": 5, "filters": {"year_from": 2025}}
    query = client.post("/query", json=payload)
    chat = client.post("/chat", json=payload)
    assert query.status_code == chat.status_code == 200
    assert calls == ["ocr", "retrieval", "ocr", "retrieval", "answer"]
    result = query.json()
    assert result["attempts"] == 1 and result["ocr"]["source_verified"] == has_source
    assert result["ocr"]["status"] == ("ok" if has_source else "unverified")
    assert bool(result["citations"]) == has_source
    events = [json.loads(line[6:]) for line in chat.text.splitlines() if line.startswith("data: {")]
    assert events[0]["status"]["ocr"] == result["ocr"]
    assert events[1] == {"text": result["text"], "media": result["media"]}
    assert "delta" in events[2] and events[-1]["citations"] == result["citations"]
    assert chat.text.endswith("data: [DONE]\n\n")
