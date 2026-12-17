"""Hợp đồng retrieval tại API và lọc trên Qdrant in-memory."""
import json
from collections import Counter

from fastapi.testclient import TestClient
from qdrant_client import QdrantClient, models

from sict_crawler.api.routes import app
from sict_crawler.core import sparse
from sict_crawler.core.config import get_settings
from sict_crawler.repository import cache, vector_store
from sict_crawler.service.embedding import embedder
from sict_crawler.service.retrieval import agent, query_rewriter, retriever, vlm


def test_rrf_counts_each_chunk_once_per_list():
    a = {"url": "/a", "chunk_id": "a", "score": .92}
    b = {"url": "/b", "chunk_id": "b", "score": .80}
    alias = {**a, "url": "/a-alias", "dense_score": .90}
    c = {"url": "/c", "chunk_id": "c", "score": .70}
    result = query_rewriter._rrf([a, alias, b], [c, alias])
    assert [h["chunk_id"] for h in result] == ["a", "c", "b"]
    assert result[0]["score"] == 1 / 61 + 1 / 62
    assert result[0]["dense_score"] == .90
    assert query_rewriter._rrf([a, alias, b]) == [a, b]


def test_follow_up_uses_one_prepared_query_for_dense_and_bm25(monkeypatch):
    calls = []
    monkeypatch.setattr(cache, "get", lambda *a: None)
    monkeypatch.setattr(cache, "put", lambda *a: None)
    monkeypatch.setattr(embedder, "embed_query", lambda query: calls.append(("embed", query)) or [1., 0.])
    monkeypatch.setattr(vector_store, "search_text", lambda *a, **k: [])
    monkeypatch.setattr(vector_store, "search_sparse",
                        lambda query, **kw: calls.append(("bm25", query)) or [])
    client = TestClient(app)
    history = [{"role": "user", "content": "Ngành Khoa học máy tính năm 2026 mã 7480101?"}]
    questions = ["Còn học phí?", "Học phí ngành Công nghệ thông tin năm 2025?"]
    for question in questions:
        response = client.post("/query", json={"question": question, "history": history})
        assert response.status_code == 200 and response.json()["attempts"] == 1
    expected = questions[0] + "\n" + history[0]["content"]
    assert calls == [("embed", expected), ("bm25", expected),
                     ("embed", questions[1]), ("bm25", questions[1])]


def test_filter_scope_on_shared_media_and_linked_chunks(monkeypatch):
    client = QdrantClient(":memory:")
    settings = get_settings().qdrant
    text_col, image_col, ocr_col = settings.collection_text, settings.collection_image, settings.collection_ocr
    vector = [1., 0.]
    for collection in (text_col, image_col, ocr_col):
        client.create_collection(
            collection, vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE),
            sparse_vectors_config={sparse.VECTOR_NAME: models.SparseVectorParams()} if collection != image_col else None,
        )
    monkeypatch.setattr(vector_store, "_client", client)
    monkeypatch.setattr(cache, "get", lambda *a: None)
    monkeypatch.setattr(cache, "put", lambda *a: None)
    monkeypatch.setattr(embedder, "embed_query_image_base64", lambda images: [vector])

    def info(doc, section, year):
        return {"document_id": doc, "section": section, "year": year, "doc_type": "article",
                "url": f"https://sict.haui.edu.vn/vn/{doc}", "title": f"Bài {doc}"}

    outside1, outside2, inside = info(1, "tin-tuc", 2024), info(2, "quy-che", 2025), info(3, "tin-tuc", 2025)
    client.upsert(text_col, [
        models.PointStruct(id=doc["document_id"], vector=vector,
                           payload={**doc, "kind": "text", "chunk_id": f'c{doc["document_id"]}',
                                    "content": doc["title"], "block_range": [4, 8], "idx": 0})
        for doc in (outside1, outside2, inside)
    ])
    client.upsert(image_col, [
        models.PointStruct(id=1, vector=vector, payload={
            "url": "/cross-match.png", "kind": "image", "media_key": "cross-match", "title": "Ngoài phạm vi",
            "document_id": [1, 2], "page_urls": [outside1["url"], outside2["url"]],
            "section": ["tin-tuc", "quy-che"], "year": [2024, 2025], "doc_type": ["article"],
        }),
        models.PointStruct(id=2, vector=vector, payload={
            "url": "/valid.png", "kind": "image", "media_key": "valid", "title": "Tiêu đề bài ngoài phạm vi",
            "document_id": [1, 3], "page_urls": [outside1["url"], inside["url"]],
            "section": ["tin-tuc"], "year": [2024, 2025], "doc_type": ["article"],
        }),
    ])
    client.upsert(ocr_col, [
        models.PointStruct(id=doc["document_id"], vector=vector, payload={
            **doc, "url": "/valid.png", "page_url": doc["url"], "media_key": "valid",
            "kind": "media_caption", "media_kind": "image", "caption": caption, "block_idx": 5,
        }) for doc, caption in ((outside1, "OCR ngoài phạm vi"), (inside, "OCR được phép"))
    ])

    scope = {"sections": ["tin-tuc"], "year_from": 2025, "year_to": 2025}
    result = agent.run("", 1, "image", scope)
    assert [source.url for source in result["text"]] == [inside["url"]]
    assert result["text"][0].via == "i2i-doc"
    assert [(source.media_key, source.parent_url) for source in result["media"]] == [("valid", inside["url"])]
    assert "OCR được phép" in result["context"] and "ngoài phạm vi" not in result["context"]
    empty = agent.run("", 5, "image", {**scope, "doc_types": ["attachment"]})
    assert empty["attempts"] == 1 and empty["text"] == empty["media"] == [] and not empty["sufficient"]


def test_video_search_and_sse_use_the_same_numbered_context(monkeypatch):
    cfg = get_settings()
    calls = Counter()
    monkeypatch.setattr(cache, "get", lambda *a: None)
    monkeypatch.setattr(cache, "put", lambda *a: None)
    monkeypatch.setattr(cfg.llm, "answer_with_image", True)
    monkeypatch.setattr(cfg.llm, "context_chars", 550)
    monkeypatch.setattr(embedder, "embed_query", lambda q: [1., 0.])
    text = dict(url="https://sict.haui.edu.vn/vn/1", title="Giới thiệu SICT", document_id=1,
                content="Giới thiệu SICT. " * 300, score=.9, chunk_id="c1")
    video = dict(document_id=[1], url="https://youtube.com/watch?v=video", title="Giới thiệu SICT",
                 caption="Giới thiệu SICT. " * 300, score=.96, media_key="frame", video_key="video",
                 timestamp=31.5, kind="video_frame")
    monkeypatch.setattr(vector_store, "search_text",
                        lambda *a, collection=None, **k: [text] if collection == cfg.qdrant.collection_text else [])
    monkeypatch.setattr(vector_store, "search_sparse", lambda *a, **k: [text])

    def search_images(vec, limit, query_filter):
        calls["image"] += 1
        assert query_filter.must[0].match.value == "video_frame"
        return [video, video]

    def answer(question, context, image, *, state):
        calls["answer"] += 1
        assert image is None and len(context.encode()) <= 550
        assert "[2] (video_frame @ 31.5s)" in context and "[1] (text)" in context
        state.update(finish="done")
        yield "Video giới thiệu SICT [2]."

    monkeypatch.setattr(vector_store, "search_images", search_images)
    monkeypatch.setattr(vlm, "stream_answer", answer)
    client = TestClient(app)
    payload = {"question": "Cho xem video giới thiệu SICT", "top_k": 1}
    data = client.post("/query", json=payload).json()
    stream = client.post("/chat", json=payload)
    events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: {")]
    assert calls == {"image": 2, "answer": 1}
    assert len(data["text"]) == len(data["media"]) == 1
    assert events[1] == {"text": data["text"], "media": data["media"]}
    assert [c["n"] for c in data["citations"]] == [1, 2]
    assert events[-1]["citations"] == [data["citations"][1]]
    assert stream.text.endswith("data: [DONE]\n\n")


def test_cache_identity_keeps_history_image_filter_ocr_and_top_k_separate(monkeypatch):
    entries = {}
    calls = []
    monkeypatch.setattr(cache, "get", entries.get)
    monkeypatch.setattr(cache, "put", lambda key, data, ttl: entries.update({key: data}))
    monkeypatch.setattr(embedder, "embed_query", lambda *a: [1., 0.])
    monkeypatch.setattr(embedder, "embed_query_image_base64", lambda *a: [[0., 1.]])
    monkeypatch.setattr(vector_store, "search_sparse", lambda *a, **k: [])
    monkeypatch.setattr(vector_store, "search_images", lambda *a, **k: [])

    def search(*args, **kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(vector_store, "search_text", search)
    variants = [
        ("Chủ đề", 2, None, None, ""),
        ("Chủ đề\nNgành CNTT", 2, None, None, ""),
        ("Chủ đề", 3, None, None, ""),
        ("Chủ đề", 2, None, {"sections": ["tin-tuc"]}, ""),
        ("Chủ đề", 2, "image-a", None, ""),
        ("Chủ đề", 2, "image-b", None, ""),
        ("Chủ đề", 2, "image-b", None, "chữ OCR"),
    ]
    for question, k, image, filters, ocr in variants:
        n = len(calls)
        retriever.retrieve(question, k, image, filters, ocr_text=ocr)
        assert len(calls) > n
    assert len(entries) == len(variants)
    n = len(calls)
    retriever.retrieve(*variants[0][:4])
    assert len(calls) == n
