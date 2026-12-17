"""FastAPI: hybrid query endpoint + chat UI + SSE streaming + media serving.

Callers: uvicorn sict_crawler.api.routes:app.
Schemas: POST /query {question, top_k} → {answer, context, sources[]}; GET / → chat UI;
         GET /media/{media_id} → image bytes from PG base64 (S3 fallback) — index v1.
         GET /media/s/{sha256} → media index v2 (bảng media).
"""
from __future__ import annotations

import hashlib
import json
import re
import asyncio
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from sict_crawler.model.orm import MediaAsset
from sict_crawler.model.schemas import QueryIn
from sict_crawler.api.mvp_ocr import read_query_ocr
from sict_crawler.repository import cache, db, storage
from sict_crawler.service.retrieval import citations, query_rewriter
from sict_crawler.service.retrieval.agent import PARTIAL_CONTEXT_NOTE

app = FastAPI(title="SICT RAG API")
from sict_crawler.api.mvp_jobs import router as mvp_jobs_router

app.include_router(mvp_jobs_router)
from sict_crawler.api import metrics as _metrics  # noqa: E402 — D13: GET /metrics (HTTP + pipeline) cho Alloy / Grafana Cloud

_metrics.instrument(app)


def _run_query(q: QueryIn, *, ocr: dict | None = None, original_question: str | None = None):
    """Threadpool dùng ngân sách HTTP embedding riêng cho request, không ảnh hưởng bulk ingest."""
    from sict_crawler.service.embedding.embedder import query_embedding_budget
    from sict_crawler.service.retrieval import agent

    with query_embedding_budget():
        kwargs = {"ocr": ocr} if ocr is not None else {}
        if original_question is not None:
            kwargs["original_question"] = original_question
        return agent.run(q.question, q.top_k, q.image, q.filters, **kwargs)


async def _retrieve_request(q: QueryIn) -> tuple[str, dict]:
    previous = next((turn.content.strip() for turn in reversed(q.history)
                     if turn.role == "user" and turn.content.strip()), "")
    question = query_rewriter.prepare_question(q.question, previous, has_image=bool(q.image))
    prepared = q.model_copy(update={"question": question})
    ocr = await read_query_ocr(q)
    kwargs = {"ocr": ocr} if ocr is not None else {}
    if question != q.question:
        kwargs["original_question"] = q.question
    return question, await run_in_threadpool(_run_query, prepared, **kwargs)


async def _readiness_checks() -> dict[str, bool]:
    """Probe ngắn, chỉ đọc; phản ánh đủ VM1 stores + VM2 embedding."""
    import httpx
    import redis
    from sqlalchemy import text

    from sict_crawler.core.config import get_settings

    settings = get_settings()

    async def postgres() -> None:
        async with db.get_engine().connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def redis_store() -> None:
        def ping() -> None:
            client = redis.Redis.from_url(settings.redis_url, socket_timeout=2, socket_connect_timeout=2)
            try:
                client.ping()
            finally:
                client.close()
        await asyncio.to_thread(ping)

    async def http_probe(url: str, expect_ok: bool = False) -> None:
        async with httpx.AsyncClient(timeout=2) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            if expect_ok and resp.json().get("ok") is not True:
                raise ValueError("embedding chưa nạp model")

    qdrant_url = f"http://{settings.qdrant.host}:{settings.qdrant.port}/readyz"
    embed_url = settings.embedding.api_base.rstrip("/").removesuffix("/v1") + "/healthz"
    probes = {
        "postgres": postgres(),
        "redis": redis_store(),
        "qdrant": http_probe(qdrant_url),
        "embed": http_probe(embed_url, expect_ok=True),
    }

    async def checked(coro) -> bool:
        try:
            await asyncio.wait_for(coro, timeout=3)
            return True
        except Exception:
            return False

    outcomes = await asyncio.gather(*(checked(probe) for probe in probes.values()))
    return dict(zip(probes, outcomes))


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/readyz")
async def readyz():
    checks = await _readiness_checks()
    ready = all(checks.values())
    return Response(content=json.dumps({"ready": ready, "services": checks}),
                    status_code=200 if ready else 503, media_type="application/json")


UI_DIR = Path(__file__).parent / "ui"

_MEDIA_TTL = 86400    # bytes ảnh theo media_id (≤1MB mới cache)
_MEDIA_MAX = 1_000_000


RESPONSE_EXCLUDE = {"content", "evidence_verified"}   # trường nội bộ chỉ dùng cho agent/context
IMAGE_ONLY_QUESTION = "Người dùng gửi một ảnh, không kèm câu hỏi. Hãy cho biết thông tin liên quan đến ảnh này."


@app.post("/query")
async def query(q: QueryIn):
    from sict_crawler.service.embedding.embedder import EmbedError
    # agent.run đồng bộ (Qdrant, embed, LLM): gọi thẳng trong handler async thì chặn event loop → mọi request
    # (cả /metrics của Alloy) xếp hàng tuần tự; tải 4 luồng 2026-10-21: p50 0,4 → 1,6 s, scrape /metrics 30 s, up=0
    try:
        _, res = await _retrieve_request(q)
    except EmbedError as exc:
        _metrics.EMBED_FAILURES.labels("query").inc()
        raise HTTPException(status_code=503, detail="Dịch vụ embedding tạm thời không sẵn sàng") from exc
    return {"answer": None, "context": res["context"], "image_status": res.get("image_status", "none"),
            "media_mode": res.get("media_mode"), "wants_file": res.get("wants_file"),
            "media_note": res.get("media_note"), "list_question": res.get("list_question"),
            "entities": res.get("entities"),
            "ocr": res.get("ocr"),
            "graph_facts": res.get("graph_facts"),
            "inputs": res.get("inputs"), "outputs": res.get("outputs"),   # D21: đầu vào / đầu ra thực tế
            "citations": citations.index(res["text"] + res["media"]),     # D24: nguồn đánh số như trong context
            "text": [s.model_dump(exclude=RESPONSE_EXCLUDE) for s in res["text"]],
            "media": [s.model_dump(exclude=RESPONSE_EXCLUDE) for s in res["media"]],
            "attempts": res["attempts"], "sufficient": res["sufficient"],
            **({"oos": True} if res.get("oos") else {})}


@app.post("/chat")
async def chat(q: QueryIn):
    """SSE streaming qua agent loop: status (attempts) → sources event →
    streamed LLM answer (context echo fallback if no LLM key)."""
    from sict_crawler.service.embedding.embedder import EmbedError

    try:
        question, res = await _retrieve_request(q)
    except EmbedError as exc:
        _metrics.EMBED_FAILURES.labels("chat").inc()
        raise HTTPException(status_code=503, detail="Dịch vụ embedding tạm thời không sẵn sàng") from exc
    tsrcs, msrcs, context = res["text"], res["media"], res["context"]
    if not res["sufficient"]:
        from sict_crawler.core.config import get_settings
        llm = get_settings().llm
        budget = llm.list_context_chars if res.get("list_question") else llm.context_chars
        if len((PARTIAL_CONTEXT_NOTE + context).encode()) <= budget:
            context = PARTIAL_CONTEXT_NOTE + context

    async def gen():
        if q.image and not q.question.strip() and res.get('image_status') == 'embedding_failed' and not (res.get('ocr') or {}).get('text'):
            yield f"data: {json.dumps({'status': {'image_status': 'embedding_failed'}})}\n\n"
            yield f"data: {json.dumps({'delta': 'Không xử lý được ảnh đính kèm (dịch vụ embedding lỗi). Vui lòng thử lại.'})}\n\n"
            yield 'data: [DONE]\n\n'
            return
        yield f"data: {json.dumps({'status': {'attempts': res['attempts'], 'sufficient': res['sufficient'], 'media_mode': res.get('media_mode'), 'wants_file': res.get('wants_file'), 'media_note': res.get('media_note'), 'list_question': res.get('list_question'), 'entities': res.get('entities'), 'inputs': res.get('inputs'), 'outputs': res.get('outputs'), 'image_status': res.get('image_status', 'none'), 'ocr': res.get('ocr')}})}\n\n"
        yield f"data: {json.dumps({'text': [s.model_dump(exclude=RESPONSE_EXCLUDE) for s in tsrcs], 'media': [s.model_dump(exclude=RESPONSE_EXCLUDE) for s in msrcs]})}\n\n"
        if res.get("oos"):
            yield f"data: {json.dumps({'delta': 'Câu hỏi nằm ngoài phạm vi thông tin của SICT.'})}\n\n"
            yield f"data: {json.dumps({'citations': []})}\n\n"
            yield "data: [DONE]\n\n"
            return
        import asyncio
        import queue
        import threading
        loop = asyncio.get_event_loop()
        streamed: list[str] = []
        q_out: queue.Queue = queue.Queue()
        SENTINEL = object()
        generation = {}

        def worker():
            """vlm.stream_answer is a sync generator doing blocking HTTP."""
            try:
                # T2 prompt cache (spec: docs/prompt_caching_multi_tier.md): hit → stream lại từ
                # cache, không gọi LLM. Default tắt; mọi key chứa đủ model/context/index.
                from sict_crawler.service.retrieval.prompt_cache import stream_answer_cached
                gen = stream_answer_cached(question or IMAGE_ONLY_QUESTION, context, state=generation)
                for chunk in gen:
                    q_out.put(chunk)
            finally:
                q_out.put(SENTINEL)

        threading.Thread(target=worker, daemon=True).start()
        got = False
        while True:
            item = await loop.run_in_executor(None, q_out.get)
            if item is SENTINEL:
                break
            got = True
            streamed.append(item)
            yield f"data: {json.dumps({'delta': item})}\n\n"
        if not got:  # no key / LLM fail → echo context
            answer = f"(LLM chưa trả lời được — đây là context truy xuất được)\n\n{context[:1500]}"
            for chunk in [answer[i:i+80] for i in range(0, len(answer), 80)]:
                streamed.append(chunk)
                yield f"data: {json.dumps({'delta': chunk})}\n\n"
        # D24: mọi câu trả lời kèm trích dẫn hợp lệ — thiếu thì ghép dòng "Nguồn:", [n] ảo bị bỏ
        said = "".join(streamed)
        final, cites = citations.enforce(said, tsrcs + msrcs)
        if final != said:
            yield f"data: {json.dumps({'delta': final[len(said):]} if final.startswith(said) else {'answer': final})}\n\n"
        yield f"data: {json.dumps({'citations': cites})}\n\n"
        if generation.get('finish') != 'done':
            yield f"data: {json.dumps({'status': {'generation': 'incomplete', 'error_code': generation.get('error_code', 'empty')}})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse((UI_DIR / "index.html").read_text(),
                        headers={"Cache-Control": "no-store"})


@app.get("/app.js")
async def app_js():
    return _ui_js("app.js")


@app.get("/md.js")
async def md_js():
    return _ui_js("md.js")


def _ui_js(name: str) -> Response:
    # index.html (no-store) gắn ?v=N vào link script: đổi N khi sửa JS để trình duyệt không dùng bản cache cũ
    return Response((UI_DIR / name).read_text(), media_type="application/javascript",
                    headers={"Cache-Control": "public, max-age=3600"})


# Logo HaUI của khung chat (lấy từ chính site sict.haui.edu.vn): chỉ phục vụ đúng các file này, không đọc đường dẫn tuỳ ý
_UI_ASSETS = {"haui-logo.svg", "haui-logo-dark.svg", "haui-emblem.svg"}


@app.get("/ui/{name}")
async def ui_asset(name: str) -> Response:
    if name not in _UI_ASSETS:
        raise HTTPException(404, "not found")
    # SVG mở thẳng như một trang: CSP chặn script/tài nguyên ngoài, chỉ cho <style> nội tuyến của file
    return Response((UI_DIR / name).read_bytes(), media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400",
                             "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
                             "X-Content-Type-Options": "nosniff"})


@app.get("/media/s/{key}")
async def media_by_key(key: str, request: Request) -> Response:
    """Media index v2 theo sha256 (bảng media). Nội dung theo hash → ETag = key, immutable."""
    from sict_crawler.model.orm import Media
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise HTTPException(404, "media not found")
    etag = f'"{key[:32]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    data = cache.get(f"ms:{key}")
    async with db.get_session() as session:
        m = await session.scalar(select(Media).where(Media.sha256 == key))
    if m is None or not m.s3_key:
        raise HTTPException(404, "media not found")
    if data is None:
        data = await run_in_threadpool(storage.Storage().get_media, m.s3_key)   # S3 đồng bộ: không chặn event loop
        if len(data) <= _MEDIA_MAX:
            cache.put(f"ms:{key}", data, _MEDIA_TTL)
    ext = m.s3_key.rsplit(".", 1)[-1].lower()
    mt = {"png": "image/png", "gif": "image/gif", "webp": "image/webp"}.get(ext, "image/jpeg")
    return Response(content=data, media_type=mt,
                    headers={"Cache-Control": "public, max-age=31536000, immutable",
                             "ETag": etag})


@app.get("/media/{media_id}")
async def media(media_id: int, request: Request) -> Response:
    """Ảnh S3-only (PG không còn base64). FE cache: ETag theo s3_key
    (content-hash, immutable) + Redis bytes cache 1 ngày (file ≤1MB)."""
    async with db.get_session() as session:
        a = await session.get(MediaAsset, media_id)
    if not a:
        raise HTTPException(404, "media not found")
    if not a.s3_key:
        if a.base64_data:  # hàng legacy trước thời S3-only
            data = storage.from_base64(a.base64_data)
            mt = "image/jpeg"
            return Response(content=data, media_type=mt,
                            headers={"Cache-Control": "public, max-age=86400"})
        raise HTTPException(404, "media has no s3 key")
    etag = f'"{hashlib.sha256(a.s3_key.encode()).hexdigest()[:32]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    data = None
    if a.s3_key:
        hit = cache.get(f"m:{media_id}")
        if hit:
            data = hit
    if data is None:
        data = await run_in_threadpool(storage.Storage().get_media, a.s3_key)
        if len(data) <= _MEDIA_MAX:
            cache.put(f"m:{media_id}", data, _MEDIA_TTL)
    mt = "image/png" if a.s3_key.lower().endswith(".png") else "image/jpeg"
    return Response(content=data, media_type=mt,
                    headers={"Cache-Control": "public, max-age=31536000, immutable",
                             "ETag": etag})
