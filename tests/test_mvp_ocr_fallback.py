"""OCR Vercel chỉ chạy sau retrieval và khi opt-in, degrade gracefully."""
import asyncio
import base64
import io
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from sict_crawler.api import mvp_ocr
from sict_crawler.model.schemas import QueryIn, Source


with io.BytesIO() as buffer:
    Image.new("RGB", (2, 2)).save(buffer, format="PNG")
    IMAGE = base64.b64encode(buffer.getvalue()).decode()


def _result(sufficient=True):
    return {"context": "[1] Trang tuyển sinh SICT", "sufficient": sufficient,
            "text": [], "media": []}


def test_ocr_default_off_does_not_call_network(monkeypatch):
    monkeypatch.delenv("MVP_OCR_POLICY", raising=False)
    monkeypatch.setenv("MVP_OCR_URL", "https://demo.vercel.app/api/ocr")
    monkeypatch.setenv("MVP_OCR_TOKEN", "key")
    result = _result(sufficient=False)
    assert asyncio.run(mvp_ocr.add_query_ocr(QueryIn(question="Đọc chữ", image=IMAGE), result)) is result


def test_ocr_requeries_sict_text_and_updates_citations(monkeypatch):
    monkeypatch.setenv("MVP_OCR_POLICY", "weak")
    monkeypatch.setenv("MVP_OCR_URL", "https://demo.vercel.app/api/ocr")
    monkeypatch.setenv("MVP_OCR_TOKEN", "key")
    calls = []

    def serve(request):
        calls.append(request)
        assert request.headers["authorization"] == "Bearer key"
        return httpx.Response(200, json={"text": "Hội thảo AI", "language": "vie+eng"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
    monkeypatch.setattr(mvp_ocr.httpx, "AsyncClient", lambda **kwargs: client)
    from sict_crawler.service.retrieval import agent
    retrievals = []

    def search(question, top_k, image, filters):
        retrievals.append((question, top_k, image, filters))
        return {**_result(), "context": "[1] Hội thảo AI — sict.haui.edu.vn",
                "text": [Source(url="https://sict.haui.edu.vn/vn/hoi-thao-ai", title="Hội thảo AI",
                                kind="text", score=0.9)]}

    monkeypatch.setattr(agent, "run", search)
    q = QueryIn(question="Đây là sự kiện nào?", image=IMAGE)
    initial = _result(sufficient=False)
    outcome = asyncio.run(mvp_ocr.add_query_ocr(q, initial))
    assert len(calls) == 1
    assert retrievals == [("Đây là sự kiện nào?\nHội thảo AI", 8, None, None)]
    assert outcome["ocr"] == {"status": "ok", "text": "Hội thảo AI", "language": "vie+eng",
                              "source_verified": True}
    assert outcome["text"][0].url.endswith("hoi-thao-ai")
    assert "Trang tuyển sinh" not in outcome["context"]
    assert outcome["sufficient"] is True
    assert initial["context"] == "[1] Trang tuyển sinh SICT"


def test_ocr_without_verified_source_removes_visual_citations(monkeypatch):
    from sict_crawler.service.retrieval import agent
    monkeypatch.setenv("MVP_OCR_POLICY", "always")
    monkeypatch.setenv("MVP_OCR_URL", "https://demo.vercel.app/api/ocr")
    monkeypatch.setenv("MVP_OCR_TOKEN", "key")
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"text": "Hội thảo AI", "language": "vie"})))
    monkeypatch.setattr(mvp_ocr.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(agent, "run", lambda *args: {**_result(sufficient=False), "text": []})
    original = {**_result(sufficient=False), "text": [Source(
        url="https://sict.haui.edu.vn/vn/khac", title="Không liên quan", kind="text", score=0.5)]}
    output = asyncio.run(mvp_ocr.add_query_ocr(QueryIn(question="Sự kiện?", image=IMAGE), original))
    assert output["text"] == [] and output["media"] == []
    assert output["sufficient"] is False
    assert output["ocr"]["source_verified"] is False
    assert "chưa được xác minh" in output["context"]


def test_ocr_requery_failure_does_not_reuse_unrelated_visual_sources(monkeypatch):
    from sict_crawler.service.retrieval import agent
    monkeypatch.setenv("MVP_OCR_POLICY", "always")
    monkeypatch.setenv("MVP_OCR_URL", "https://demo.vercel.app/api/ocr")
    monkeypatch.setenv("MVP_OCR_TOKEN", "key")
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"text": "Hội thảo AI", "language": "vie"})))
    monkeypatch.setattr(mvp_ocr.httpx, "AsyncClient", lambda **kwargs: client)

    def unavailable(*args):
        raise RuntimeError("index offline")

    monkeypatch.setattr(agent, "run", unavailable)
    original = {**_result(sufficient=False), "text": [Source(
        url="https://sict.haui.edu.vn/vn/khac", title="Không liên quan", kind="text", score=0.5)]}
    output = asyncio.run(mvp_ocr.add_query_ocr(QueryIn(question="Đọc chữ poster", image=IMAGE), original))
    assert output["ocr"]["status"] == "unverified"
    assert output["ocr"]["reason"] == "retrieval_unavailable"
    assert output["ocr"]["source_verified"] is False
    assert output["text"] == [] and output["media"] == []
    assert output["sufficient"] is False
    assert "chưa được xác minh" in output["context"]


def test_ocr_explicit_read_text_and_failed_upstream(monkeypatch):
    monkeypatch.setenv("MVP_OCR_POLICY", "weak")
    monkeypatch.setenv("MVP_OCR_URL", "https://demo.vercel.app/api/ocr")
    monkeypatch.setenv("MVP_OCR_TOKEN", "key")
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(504)))
    monkeypatch.setattr(mvp_ocr.httpx, "AsyncClient", lambda **kwargs: client)
    q = QueryIn(question="Trong ảnh ghi gì?", image=IMAGE)
    outcome = asyncio.run(mvp_ocr.add_query_ocr(q, _result(sufficient=True)))
    assert outcome["ocr"]["status"] == "unavailable"
    assert outcome["context"] == _result()["context"]


def test_ocr_skips_unneeded_or_invalid_inputs(monkeypatch):
    monkeypatch.setenv("MVP_OCR_POLICY", "weak")
    monkeypatch.setenv("MVP_OCR_URL", "https://demo.vercel.app/api/ocr")
    monkeypatch.setenv("MVP_OCR_TOKEN", "key")
    enough = _result()
    assert asyncio.run(mvp_ocr.add_query_ocr(QueryIn(question="Ai trong ảnh?", image=IMAGE), enough)) is enough
    invalid = asyncio.run(mvp_ocr.add_query_ocr(QueryIn.model_construct(question="Đọc chữ", image="??"), enough))
    assert invalid["ocr"]["status"] == "skipped"
    assert invalid["ocr"]["reason"] == "invalid_image"
    assert invalid["ocr"]["note"]


def test_hybrid_chat_ocr_after_retrieval_before_answer(monkeypatch):
    from sict_crawler.api.routes import app
    from sict_crawler.core.config import get_settings
    from sict_crawler.service.retrieval import graph, prompt_cache

    monkeypatch.setattr(get_settings().llm, "router_mode", "hybrid")
    monkeypatch.setenv("MVP_OCR_POLICY", "weak")
    monkeypatch.setenv("MVP_OCR_URL", "https://demo.vercel.app/api/ocr")
    monkeypatch.setenv("MVP_OCR_TOKEN", "key")
    stages = []

    class FakeGraph:
        def stream(self, state, **kwargs):
            stages.append("retrieval")
            result = _result(sufficient=False)
            yield from graph._answer_events(state["question"], state["image"],
                                             state["postprocess_result"](result))

    def recognize(request):
        stages.append("ocr")
        return httpx.Response(200, json={"text": "Hội thảo AI", "language": "vie+eng"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(recognize))
    monkeypatch.setattr(mvp_ocr.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(graph, "_chat_graph", FakeGraph())
    from sict_crawler.service.retrieval import agent
    monkeypatch.setattr(agent, "run", lambda *args: {
        **_result(), "context": "[1] Hội thảo AI", "text": [Source(
            url="https://sict.haui.edu.vn/vn/hoi-thao-ai", title="Hội thảo AI",
            kind="text", score=0.95, cite="Hội thảo AI")],
    })

    def stream_answer(question, context, image, *, state=None):
        stages.append("answer")
        assert "Hội thảo AI" in context
        yield "Hội thảo AI"
        if state is not None:
            state["finish"] = "done"

    monkeypatch.setattr(prompt_cache, "stream_answer_cached", stream_answer)
    response = TestClient(app).post("/chat", json={"question": "Đây là sự kiện nào?", "image": IMAGE})
    events = [__import__("json").loads(frame[6:]) for frame in response.text.splitlines()
              if frame.startswith("data: ") and frame != "data: [DONE]"]
    assert response.status_code == 200
    assert stages == ["retrieval", "ocr", "answer"]
    assert events[0]["status"]["ocr"]["status"] == "ok"
    assert events[-1]["citations"][0]["url"].endswith("hoi-thao-ai")
    assert response.text.endswith("data: [DONE]\n\n")


@pytest.mark.parametrize("body,status", [([], "unavailable"), ({"text": "  "}, "empty")])
def test_ocr_bad_or_empty_response_preserves_visual(monkeypatch, body, status):
    monkeypatch.setenv("MVP_OCR_POLICY", "always")
    monkeypatch.setenv("MVP_OCR_URL", "https://demo.vercel.app/api/ocr")
    monkeypatch.setenv("MVP_OCR_TOKEN", "key")
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=body)))
    monkeypatch.setattr(mvp_ocr.httpx, "AsyncClient", lambda **kwargs: client)
    original = _result()
    outcome = asyncio.run(mvp_ocr.add_query_ocr(QueryIn(question="Đọc chữ", image=IMAGE), original))
    assert {k: v for k, v in outcome.items() if k != "ocr"} == original
    assert outcome["ocr"]["status"] == status
    assert outcome["ocr"]["note"]


def test_ocr_out_of_scope_skips_network(monkeypatch):
    monkeypatch.setenv("MVP_OCR_POLICY", "always")
    original = {**_result(False), "oos": True}
    outcome = asyncio.run(mvp_ocr.add_query_ocr(QueryIn(question="Đọc chữ", image=IMAGE), original))
    assert outcome is original


def test_ocr_weak_requery_keeps_verified_visual_and_isolates_cache(monkeypatch):
    from sict_crawler.service.retrieval import agent, retriever
    monkeypatch.setenv("MVP_OCR_POLICY", "always")
    monkeypatch.setenv("MVP_OCR_URL", "https://demo.vercel.app/api/ocr")
    monkeypatch.setenv("MVP_OCR_TOKEN", "key")
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"text": "Hội thảo AI"})))
    monkeypatch.setattr(mvp_ocr.httpx, "AsyncClient", lambda **kwargs: client)
    keys = []
    def search(question, top_k, image, filters):
        keys.append(retriever.query_cache_key(question, top_k))
        assert retriever.OCR_CACHE_SCOPE.get()
        return {**_result(), "text": [Source(url="https://example.com/fake", title="Fake", kind="text", score=1)]}
    monkeypatch.setattr(agent, "run", search)
    original = {**_result(), "text": [Source(url="https://sict.haui.edu.vn/vn/verified", title="Verified", kind="text", score=0.9)]}
    outcome = asyncio.run(mvp_ocr.add_query_ocr(QueryIn(question="Đọc chữ", image=IMAGE), original))
    assert outcome["text"] == original["text"]
    assert outcome["sufficient"] is True
    assert outcome["context"].startswith(original["context"])
    assert "Hội thảo AI" in outcome["context"]
    assert outcome["ocr"]["source_verified"] is False
    assert keys != [retriever.query_cache_key("Đọc chữ\nHội thảo AI", 8)]
    assert not retriever.OCR_CACHE_SCOPE.get()


@pytest.fixture
def ocr_service(monkeypatch):
    monkeypatch.setenv("MVP_OCR_POLICY", "weak")
    monkeypatch.setenv("MVP_OCR_URL", "https://demo.vercel.app/api/ocr")
    monkeypatch.setenv("MVP_OCR_TOKEN", "key")

    def serve(*bodies):
        requests = []
        expected = iter(bodies)

        def recognize(request):
            requests.append(json.loads(request.content)["image_base64"])
            return httpx.Response(200, json=next(expected))

        client = httpx.AsyncClient(transport=httpx.MockTransport(recognize))
        monkeypatch.setattr(mvp_ocr.httpx, "AsyncClient", lambda **kwargs: client)
        return requests

    return serve


def test_low_confidence_ocr_retries_with_enhanced_image(ocr_service, monkeypatch):
    from sict_crawler.service.retrieval import agent

    requests = ocr_service({"text": "Hội tháo Al", "confidence": 43},
                           {"text": "Hội thảo AI", "confidence": 92})
    retrievals = []

    def search(question, top_k, image, filters):
        retrievals.append((question, image, filters))
        return {**_result(), "context": "[1] Hội thảo AI", "text": [Source(
            url="https://sict.haui.edu.vn/vn/hoi-thao", title="Hội thảo AI", kind="text", score=0.9)]}

    monkeypatch.setattr(agent, "run", search)
    q = QueryIn(question="Đọc chữ trên poster", image=IMAGE, filters={"year_from": 2026})
    output = asyncio.run(mvp_ocr.add_query_ocr(q, _result(sufficient=False)))
    assert len(requests) == 2 and requests[0] == IMAGE and requests[1] != IMAGE
    with Image.open(io.BytesIO(base64.b64decode(requests[1]))) as enhanced:
        assert enhanced.format == "JPEG" and enhanced.size == (4, 4)
    assert retrievals == [("Đọc chữ trên poster\nHội thảo AI", None, {"year_from": 2026})]
    assert output["ocr"]["source_verified"] and "Hội tháo Al" not in output["context"]


@pytest.mark.parametrize("has_match", [False, True])
def test_unreadable_upload_retries_image_search_without_claiming_identity(ocr_service, monkeypatch, has_match):
    from sict_crawler.service.retrieval import agent

    requests = ocr_service({"text": ""}, {"text": "Dhc A1", "confidence": 20})
    calls = []

    def search(question, top_k, image, filters):
        calls.append((question, image, filters))
        return {**_result(), "media": [Source(url="https://sict.haui.edu.vn/poster.jpg",
            title="Poster", kind="image", score=0.9, via="i2i" if has_match else "clip")]}

    monkeypatch.setattr(agent, "run", search)
    q = QueryIn(question="Ảnh này là sự kiện nào?", image=IMAGE, filters={"year_to": 2026})
    output = asyncio.run(mvp_ocr.add_query_ocr(q, _result(sufficient=False)))
    assert len(requests) == 2
    assert calls == [(q.question, requests[1], q.filters)]
    assert output["ocr"]["note"] and not output["sufficient"] and "Dhc A1" not in output["context"]
    assert bool(output["media"]) == has_match
    assert ("chưa xác nhận được hai ảnh" in output["context"]) == has_match


def test_ocr_does_not_verify_same_topic_with_different_text(ocr_service, monkeypatch):
    from sict_crawler.service.retrieval import agent

    ocr_service({"text": "Hội thảo An toàn dữ liệu", "confidence": 94})
    monkeypatch.setattr(agent, "run", lambda *args: {**_result(), "text": [Source(
        url="https://sict.haui.edu.vn/vn/hoi-thao", title="Hội thảo Trí tuệ nhân tạo", kind="text", score=0.9)]})
    q = QueryIn(question="Sự kiện nào?", image=IMAGE)
    output = asyncio.run(mvp_ocr.add_query_ocr(q, _result(sufficient=False)))
    assert output["ocr"]["source_verified"] is False and not output["text"] and not output["sufficient"]


@pytest.mark.parametrize("entrypoint,mode", [("query", "rules"), ("chat", "rules"), ("chat", "hybrid")])
def test_stored_image_ocr_keeps_source_number_on_api(entrypoint, mode, ocr_service, monkeypatch):
    from sict_crawler.api import routes
    from sict_crawler.core.config import get_settings
    from sict_crawler.service.retrieval import graph, prompt_cache

    key = "a" * 64
    source = Source(url="https://sict.haui.edu.vn/poster.jpg", parent_url="https://sict.haui.edu.vn/vn/hoi-thao",
                    title="Poster", kind="image", media_key=key, score=0.9)
    result = {**_result(), "attempts": 1, "context": "[1] Bài hội thảo\n[2] Poster", "media": [source],
              "text": [Source(url=source.parent_url, title="Bài hội thảo", kind="text", score=0.9)]}
    requests = ocr_service({"text": "", "confidence": 0}, {"text": "Phòng hội thảo", "confidence": 89})
    keys = []

    async def load(store_key):
        keys.append(store_key)
        return base64.b64decode(IMAGE)

    def stream_graph(question, top_k, image, filters, postprocess):
        yield from graph._answer_events(question, image, postprocess(result))

    def stream_answer(question, context, image, *, state):
        assert image is None
        assert "[2] Chữ đọc lại từ ảnh nguồn (OCR, có thể sai): Phòng hội thảo" in context
        state["finish"] = "done"
        yield "Phòng hội thảo [2]"

    monkeypatch.setattr(mvp_ocr, "_load_source_image", load)
    monkeypatch.setattr(routes, "_run_query", lambda q: result)
    monkeypatch.setattr(get_settings().llm, "router_mode", mode)
    monkeypatch.setattr(graph, "stream_chat", stream_graph)
    monkeypatch.setattr(prompt_cache, "stream_answer_cached", stream_answer)
    response = TestClient(routes.app).post(f"/{entrypoint}", json={"question": "Đọc chữ trong ảnh poster"})
    assert response.status_code == 200 and len(requests) == 2 and keys == [key]
    if entrypoint == "query":
        output = response.json()
        assert output["ocr"]["source_no"] == 2 and "Phòng hội thảo" in output["context"]
        citations = output["citations"]
    else:
        events = [json.loads(line[6:]) for line in response.text.splitlines()
                  if line.startswith("data: ") and line != "data: [DONE]"]
        assert events[0]["status"]["ocr"]["source_no"] == 2
        assert any(e.get("delta") == "Phòng hội thảo [2]" for e in events)
        citations = events[-1]["citations"]
    assert any(c["n"] == 2 and c["url"] == source.url for c in citations)
    assert result["media"][0].parent_url == source.parent_url


def test_text_only_question_with_no_image_skips_ocr(ocr_service):
    requests = ocr_service()
    original = _result()
    q = QueryIn(question="Đọc nội dung quy chế đào tạo")
    assert asyncio.run(mvp_ocr.add_query_ocr(q, original)) is original
    assert not requests


@pytest.mark.parametrize("mode", ["rules", "hybrid"])
def test_chat_reports_unreadable_image_once(ocr_service, monkeypatch, mode):
    from sict_crawler.api import routes
    from sict_crawler.core.config import get_settings
    from sict_crawler.service.retrieval import graph, prompt_cache

    requests = ocr_service({"text": ""}, {"text": "?"})
    source = Source(url="https://sict.haui.edu.vn/poster.jpg", parent_url="https://sict.haui.edu.vn/vn/hoi-thao",
                    title="Poster", kind="image", media_key="a" * 64, score=0.9)
    result = {**_result(), "attempts": 1, "media": [source]}

    async def load(_):
        return base64.b64decode(IMAGE)

    def stream_graph(question, top_k, image, filters, postprocess):
        yield from graph._answer_events(question, image, postprocess(result))

    def stream_answer(question, context, image, *, state):
        state["finish"] = "done"
        yield "Có ảnh poster trong bài [1]."

    monkeypatch.setattr(mvp_ocr, "_load_source_image", load)
    monkeypatch.setattr(routes, "_run_query", lambda q: result)
    monkeypatch.setattr(get_settings().llm, "router_mode", mode)
    monkeypatch.setattr(graph, "stream_chat", stream_graph)
    monkeypatch.setattr(prompt_cache, "stream_answer_cached", stream_answer)
    response = TestClient(routes.app).post("/chat", json={"question": "Đọc chữ trong ảnh poster"})
    events = [json.loads(line[6:]) for line in response.text.splitlines()
              if line.startswith("data: ") and line != "data: [DONE]"]
    assert len(requests) == 2
    notice = events[0]["status"]["ocr"]["note"]
    assert sum(notice in event.get("delta", "") for event in events) == 1
    assert events[-1]["citations"][0]["url"] == source.url


def test_answer_with_ocr_and_uploaded_image_sends_text_by_default(monkeypatch):
    from sict_crawler.core.config import get_settings
    from sict_crawler.service.retrieval import vlm

    monkeypatch.delenv("LLM_ANSWER_WITH_IMAGE", raising=False)
    llm = type(get_settings().llm)()
    llm.api_key = "test-key"
    monkeypatch.setattr(vlm, "get_settings", lambda: type("Settings", (), {"llm": llm})())

    def stream(config, body, state):
        message = body["messages"][0]["content"]
        assert isinstance(message, str) and "Hội thảo AI" in message
        state.update(wrote=1, finish="done")
        yield "Hội thảo AI"

    monkeypatch.setattr(vlm, "_stream_once", stream)
    assert list(vlm.stream_answer("Đọc chữ", "OCR: Hội thảo AI", IMAGE)) == ["Hội thảo AI"]


def test_ocr_retries_share_deadline(ocr_service, monkeypatch):
    monkeypatch.setattr(mvp_ocr, "_OCR_TIMEOUT", 0.25)
    calls = []

    async def slow_retry(request):
        calls.append(request)
        if len(calls) == 2:
            await asyncio.sleep(1)
        return httpx.Response(200, json={"text": "", "confidence": 0})

    client = httpx.AsyncClient(transport=httpx.MockTransport(slow_retry))
    monkeypatch.setattr(mvp_ocr.httpx, "AsyncClient", lambda **kwargs: client)
    result = _result()
    output = asyncio.run(mvp_ocr.add_query_ocr(QueryIn(question="Đọc chữ", image=IMAGE), result))
    assert len(calls) == 2 and output["ocr"]["reason"] == "timeout"
    assert output["context"] == result["context"]
