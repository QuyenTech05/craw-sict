"""Truy xuất v3: dense và BM25 cho chữ, chọn media theo độ khớp và bài nguồn."""
from __future__ import annotations

import hashlib
import contextvars
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

from sict_crawler.core import sparse
from sict_crawler.core.config import get_settings
from sict_crawler.core.text import fold
from sict_crawler.model.schemas import Source
from sict_crawler.repository import cache, vector_store
from sict_crawler.service.embedding import embedder
from sict_crawler.service.retrieval import filters as F
from sict_crawler.service.retrieval.sources import media_sources, text_sources

OCR_CACHE_SCOPE = contextvars.ContextVar("ocr_cache_scope", default="")

QUERY_TTL = 600      # kết quả retrieve theo câu hỏi (giây)
DOC_MEDIA_LIMIT = 32  # A: số ảnh / khung hình tối đa lấy từ các bài chữ đứng đầu (gate chia lượt theo hit chữ)
# Tầng GIAI ĐOẠN của truy vấn song song (2026-10-25): nhúng ảnh truy vấn, nhánh media chạy cùng nhánh chữ. Tầng dưới là
# vector_store.parallel (nhánh) → _per_collection (collection): việc ở tầng này chỉ chờ tầng dưới, không kẹt khi đầy.
_STAGE_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="retrieve-stage")
_LOG = logging.getLogger(__name__)


def index_tag() -> str:
    """Fingerprint ba collection v3 để không dùng lại cache khi đổi index."""
    q = get_settings().qdrant
    return f"{q.collection_text}|{q.collection_image}|{q.collection_ocr}"


def query_cache_key(question: str, top_k: int, filters_key: str = "", index: str | None = None) -> str:
    index = index_tag() if index is None else index
    # Eval paired chạy hai API riêng; namespace theo lần đo để tránh cache cũ làm lệch latency/quality.
    # Khi không có env này, cache key production giữ nguyên từng byte.
    namespace = os.environ.get("SICT_EVAL_CACHE_NAMESPACE", "")
    if namespace:
        index = f"{index}|eval:{namespace}"
    if scope := OCR_CACHE_SCOPE.get():
        index = f"{index}|ocr:{scope}"
    identity = json.dumps([question, top_k, filters_key, index], ensure_ascii=False)
    return "q:v15:" + hashlib.sha256(identity.encode()).hexdigest()


def _media_candidates(img_query_vecs: list[list[float]], terms: list[str], limit: int,
                      f: F.QueryFilters, text: str = "",
                      image_vecs: list[list[float]] | None = None, wants_video: bool = False,
                      caption_vec: list[float] | None = None,
                      max_calls: int | None = None,
                      allowed_legs: tuple[str, ...] | None = None) -> list[dict]:
    """Ứng viên media cho router.gate, giữ ĐIỂM GỐC theo loại (không RRF):
    CLIP ảnh (clip, raw_score=cosine) + caption khớp từ khoá (caption_kw, không điểm: gate chỉ nhận khi gắn bài chữ).
    image_vecs: vector của ẢNH người dùng gửi (D21, không gian jina) → modality "i2i", ngưỡng riêng; legacy CLIP thì
    ảnh gửi lên nằm chung img_query_vecs.
    wants_video (câu đòi video, D 2026-11-05): thêm 1 lượt CLIP chỉ trong khung hình video và 1 lượt dense chỉ trong
    caption video (tiêu đề + phụ đề, `caption_vec` cùng không gian collection ocr) — ảnh thường đông gấp nhiều lần nên
    trước đây chiếm hết top (v002 "xem video giới thiệu CTĐT CNTT" → 8/8 ảnh)."""
    from qdrant_client.models import FieldCondition, Filter, MatchValue

    qf = F.to_qdrant(f)
    calls: list = []   # mỗi lượt Qdrant 1 hàm → vector_store.parallel
    frames = Filter(must=[FieldCondition(key="kind", match=MatchValue(value="video_frame"))])
    searches = (("image", "clip", img_query_vecs, qf),
                ("image", "i2i", image_vecs or [], qf),
                ("video", "clip", img_query_vecs if wants_video else [], vector_store._and(qf, frames)))
    if allowed_legs is not None:
        # Ảnh người dùng gửi cần giữ chỗ i2i khi budget nhỏ.
        searches = (searches[1], searches[0], searches[2])
    for leg, modality, vecs, flt in searches:
        if allowed_legs is not None and leg not in allowed_legs:
            continue
        for v in vecs:
            calls.append(lambda v=v, modality=modality, flt=flt: [
                {**h, "modality": modality, "raw_score": h.get("score")}
                for h in vector_store.search_images(v, limit=limit, query_filter=flt)])
    cap_only = vector_store._and(qf, Filter(must=[
        FieldCondition(key="kind", match=MatchValue(value="media_caption"))]))

    def captions():
        try:
            hits = vector_store.keyword_search(text or " ".join(terms), terms[:3], limit=limit,
                                               query_filter=cap_only, collection=vector_store.ocr_collection())
        except Exception:
            hits = []
        return [{**h, "modality": "caption_kw", "raw_score": None} for h in hits if h.get("kind") == "media_caption"]
    if (text or terms) and (allowed_legs is None or "caption" in allowed_legs):
        calls.append(captions)
    if wants_video and caption_vec is not None and (allowed_legs is None or "video" in allowed_legs):
        vcap = vector_store._and(cap_only, Filter(must=[FieldCondition(key="media_kind", match=MatchValue(value="video"))]))

        def video_captions():
            try:
                hits = vector_store.search_text(caption_vec, limit=limit, query_filter=vcap,
                                                collection=vector_store.ocr_collection())
            except Exception:
                hits = []
            return [{**h, "modality": "caption", "raw_score": h.get("score")} for h in hits]
        calls.append(video_captions)
    if max_calls is not None:
        calls = calls[:max(0, max_calls)]
    return [h for part in vector_store.parallel(calls) for h in part]


def retrieve_with_plan(question, plan, *, text_kwargs: dict,
                       media_kwargs: dict | None = None):
    """Chạy độc lập các group, fusion riêng và giữ rank provenance.

    Caller tạo embeddings/filters trước khi gọi. Cắt số leg theo budget để tránh
    số lượt Qdrant tăng không giới hạn khi câu hỏi sinh nhiều alias/phrase.
    """
    from sict_crawler.service.retrieval import query_rewriter
    from sict_crawler.service.retrieval.fusion import RankedList, fuse_text_lists, fuse_media_lists
    from sict_crawler.service.retrieval.reranker import rank_candidates

    start = time.monotonic()
    media_budget = min(4, max(1, plan.max_qdrant_calls // 3)) if media_kwargs and plan.media_legs else 0
    text_budget = max(0, plan.max_qdrant_calls - media_budget)
    tfut = _STAGE_POOL.submit(query_rewriter.hybrid_search_text,
                              return_ranked_lists=True, max_legs=text_budget,
                              allowed_legs=plan.text_legs, **text_kwargs) if text_budget else None
    mfut = _STAGE_POOL.submit(_media_candidates, max_calls=media_budget,
                              allowed_legs=plan.media_legs, **media_kwargs) if media_budget else None
    text_lists = tfut.result() if tfut else []
    text_candidates = fuse_text_lists(text_lists)
    text_candidates = rank_candidates(question, text_candidates, profile=plan.rerank_profile,
                                       top_n=min(len(text_candidates), plan.text_candidate_limit),
                                       timeout_ms=get_settings().retrieval.rerank_timeout_ms)
    try:
        media_hits = mfut.result() if mfut else []
    except Exception:
        _LOG.exception("retrieval_media_group_failed")
        media_hits = []
    groups: dict[str, list[dict]] = {}
    for hit in media_hits:
        groups.setdefault(str(hit.get("modality") or "clip"), []).append(hit)
    media_candidates = fuse_media_lists([RankedList(name, tuple(hits)) for name, hits in groups.items()])
    media_candidates = media_candidates[:plan.media_candidate_limit]
    trace = {"route": plan.mode,
             "leg_counts": {"text": len(text_lists), "media": len(groups)},
             "stage_ms": {"groups": round((time.monotonic() - start) * 1000, 2)},
             "evidence": "pending", "media_gate": "pending"}
    return text_candidates, media_candidates, trace


def _linked_media_hits(question: str, text_hits: list[dict], kept: list[dict], entities=(),
                       *, wants_video: bool = False) -> tuple[list[dict], int]:
    """Đối chiếu provenance và chủ đề sau video-dedup, giữ media-only có bằng chứng."""
    from sict_crawler.core.sparse import question_terms, tokens
    from sict_crawler.service.retrieval.evidence_linking import link_evidence
    from sict_crawler.service.retrieval.fusion import RankedList, _key, fuse_media_lists, fuse_text_lists
    from sict_crawler.service.retrieval.router import is_video

    text_group = fuse_text_lists([RankedList("text", tuple(text_hits))])
    media_group = fuse_media_lists([RankedList("media", tuple(kept))])
    links = link_evidence(question, text_group, media_group, tuple(entities))
    verified = {link.media_id for link in links.links}
    fused = {candidate.candidate_id: candidate.payload for candidate in media_group}
    # Từ về hình thức yêu cầu media không chứng minh chủ đề. Một video có
    # provenance thật vẫn có thể nói về chuyện hoàn toàn khác với câu hỏi.
    topic = set(question_terms(question)) - {
        "video", "clip", "anh", "hinh", "chup", "huong", "dan", "gioi", "thieu",
    }
    by_doc = {str(doc): [] for h in text_hits for doc in (
        h.get("document_id") if isinstance(h.get("document_id"), list)
        else [h.get("document_id")]) if doc is not None}
    for hit in text_hits:
        docs = hit.get("document_id")
        for doc in (docs if isinstance(docs, list) else [docs]):
            if doc is not None and str(doc) in by_doc:
                by_doc[str(doc)].append(str(hit.get("title") or "") + " " + str(hit.get("content") or ""))
    seen: set[str] = set()
    filtered: list[dict] = []
    for hit in kept:
        key = _key(hit, "media")
        if key in seen:
            continue
        if wants_video and not is_video(hit) and hit.get("modality") != "i2i":
            continue
        docs = hit.get("document_id")
        descriptions = [str(hit.get(field) or "") for field in
                        ("title", "caption", "ocr_text", "subtitle")]
        for doc in (docs if isinstance(docs, list) else [docs]):
            descriptions.extend(by_doc.get(str(doc), []))
        if topic and hit.get("modality") != "i2i":
            matched = topic.intersection(tokens(" ".join(descriptions)))
            # Chỉ yêu cầu một từ nội dung với câu ngắn; câu dài phải có
            # ít nhất hai tín hiệu, tránh nhận nhầm do một từ chung.
            required = 2 if len(topic) >= 4 else 1
            if len(matched) < required:
                continue
        if key in verified or hit.get("modality") == "i2i":
            merged = dict(hit)
            enriched = fused.get(key, {})
            for field_name in ("caption", "ocr_text", "subtitle"):
                if not merged.get(field_name) and enriched.get(field_name):
                    merged[field_name] = enriched[field_name]
            if key in verified:
                merged["evidence_verified"] = True
            filtered.append(merged)
            seen.add(key)
    return filtered, len(links.links)


def _doc_media(vec: list[float] | None, docs: list, limit: int, qf=None) -> list[dict]:
    """A (2026-11-05): ảnh / khung hình của chính các bài đứng đầu nhánh chữ (`document_id` của point ảnh là danh sách
    bài dùng chung) — 1 lượt Qdrant lọc theo bài, xếp theo cosine câu hỏi↔ảnh (modality `doc`, raw_score = cosine,
    cùng ngưỡng với clip). Trước đây ứng viên chỉ đến từ CLIP / caption toàn collection, nên bài đúng hạng 1–2 nhánh chữ
    vẫn có 0/8 ảnh trong kết quả (media_v1 m001 / m023 / m027) và câu không có từ khoá ảnh không có ảnh nào."""
    from qdrant_client.models import FieldCondition, Filter, MatchAny
    ids = [int(d) for d in dict.fromkeys(docs) if isinstance(d, int) or str(d).isdigit()]
    if vec is None or not ids:
        return []
    flt = vector_store._and(qf, Filter(must=[FieldCondition(key="document_id", match=MatchAny(any=ids))]))
    try:
        hits = vector_store.search_images(vec, limit=limit, query_filter=flt)
    except Exception:
        return []
    return [{**h, "modality": "doc", "raw_score": h.get("score")} for h in hits]


def _as_media(h: dict) -> dict:
    """Caption point (sict_text) → dạng media payload cho media_sources."""
    if h.get("kind") == "media_caption":
        return {**h, "kind": h.get("media_kind", "image")}
    return h


def _image_tag(b64: str | None) -> str:
    return "|img:" + hashlib.sha256(b64.encode()).hexdigest()[:20] if b64 else ""


def _query_image_vec(b64: str | None) -> list[float] | None:
    """Vector của ảnh người dùng gửi; ảnh hỏng/không giải mã được → None (truy vấn chạy tiếp bằng chữ)."""
    if not b64:
        return None
    try:
        v = embedder.embed_query_image_base64([b64])
    except embedder.EmbedError:
        raise
    except Exception:
        return None
    return v[0] if v else None


def _image_block(media_key: str | None, doc_id: int, qf=None) -> int | None:
    """Block chứa ảnh `media_key` trong bài `doc_id` (D23), đọc từ điểm caption của ảnh đó — điểm ảnh chung
    nhiều bài nên không mang vị trí. None = dữ liệu cũ chưa có cấu trúc."""
    from qdrant_client.models import FieldCondition, Filter, MatchValue
    if not media_key:
        return None
    try:
        caps = vector_store.scroll_text(vector_store._and(qf, Filter(must=[
            FieldCondition(key="kind", match=MatchValue(value="media_caption")),
            FieldCondition(key="media_key", match=MatchValue(value=media_key)),
            FieldCondition(key="document_id", match=MatchValue(value=doc_id))])), limit=4,
            collection=vector_store.ocr_collection())
    except Exception:
        return None
    return next((c["block_idx"] for c in caps if c.get("block_idx") is not None), None)


def _doc_chunks(doc_id, qf=None) -> list[dict]:
    """Mọi chunk chữ (không caption) của 1 bài trong collection chữ đang phục vụ."""
    from qdrant_client.models import FieldCondition, Filter, MatchValue
    try:
        return [c for c in vector_store.scroll_text(vector_store._and(qf, Filter(must=[
            FieldCondition(key="document_id", match=MatchValue(value=doc_id))])),
            collection=get_settings().qdrant.collection_text) if c.get("kind") != "media_caption"]
    except Exception:
        return []


def list_neighbors(hits: list[dict], n_docs: int, window: int = 1, qf=None) -> list[dict]:
    """Câu liệt kê (thử nghiệm 2026-11-02): đoạn liền trước / liền sau (±window theo `idx`) của các đoạn thuộc `n_docs`
    bài đứng đầu. Phần mở đầu khớp câu hỏi, còn danh sách hay nằm ở đoạn kế bên; mỗi bài chỉ lấy 1 đoạn nên mất.
    Bỏ đoạn đã có trong `hits`. Trả về theo thứ tự bài rồi `idx`, gắn via="neighbor"."""
    docs = list(dict.fromkeys(h.get("document_id") for h in hits if isinstance(h.get("document_id"), int)))[:n_docs]
    have = {(h.get("document_id"), h.get("idx")) for h in hits}
    out = []
    for d in docs:
        mine = {h.get("idx") for h in hits if h.get("document_id") == d}
        want = {i + o for i in mine if i is not None for o in range(-window, window + 1) if o}
        for c in sorted(_doc_chunks(d, qf), key=lambda c: c.get("idx", 0)):
            if c.get("idx") in want and (d, c.get("idx")) not in have:
                out.append({**c, "via": "neighbor", "score": 0.0})
                have.add((d, c.get("idx")))
    return out


def _chunks_around(doc_id: int, block_idx: int, limit: int = 2, qf=None) -> list[dict]:
    """Chunk chữ sát ảnh ở block `block_idx` (D24 — ngữ cảnh phụ cận để ánh xạ ảnh về trang): chunk có block
    nằm trong khoảng của nó trước; ảnh ở ranh giới giữa hai chunk thì lấy chunk liền trước + liền sau."""
    chunks = [chunk for chunk in _doc_chunks(doc_id, qf) if chunk.get("block_range")]
    inside = [c for c in chunks if c["block_range"][0] <= block_idx <= c["block_range"][1]]
    if inside:
        return inside[:limit]
    before = max((c for c in chunks if c["block_range"][1] < block_idx), key=lambda c: c["block_range"][1], default=None)
    after = min((c for c in chunks if c["block_range"][0] > block_idx), key=lambda c: c["block_range"][0], default=None)
    return [c for c in (before, after) if c][:limit]


def _linked_doc_hits(ivec: list[float], kept: list[dict], qf, text_hits=()) -> list[dict]:
    """U4/D24: bài chứa ảnh giống ảnh người dùng gửi → đoạn chữ gần ảnh đó (theo block) làm ngữ cảnh; ảnh chưa
    có vị trí block thì lấy đoạn giống vector ảnh nhất của bài. Điểm = độ giống của ảnh."""
    from sict_crawler.service.retrieval import router
    linked: list[dict] = []
    pairs = {(d, h.get("media_key")): h for h in kept if h.get("modality") == "i2i"
             for d in router._docs_of(h)}
    pairs = list(pairs.items())[:3]
    known_docs = {str(h.get("document_id")) for h in text_hits}
    for (d, media_key), media in pairs:
        if not d.isdigit():
            continue
        hits = []
        blk = media.get("block_idx") if "block_idx" in media else _image_block(media_key, int(d), qf)
        if blk is not None:
            hits = _chunks_around(int(d), blk, qf=qf)
        if not hits and d not in known_docs:
            try:
                hits = [h for h in vector_store.search_text(
                    ivec, limit=2, filter_document_id=int(d), query_filter=qf,
                    collection=get_settings().qdrant.collection_text) if h.get("kind") != "media_caption" and h["score"] >= get_settings().router.i2t_min]
            except Exception:
                hits = []
        linked += [{**h, "via": "i2i-doc"} for h in hits]
    return linked


def _doc_key(h: dict):
    d = h.get("document_id")
    return tuple(d) if isinstance(d, list) else (d if d is not None else h.get("url"))


_HEADER = re.compile(r"^\s*\[[^\]]*\]\s*")


def _title_only(h: dict) -> bool:
    """Mảnh chỉ gồm header ngữ cảnh + đúng tiêu đề (đoạn mở đầu trang có bảng): không có gì cho LLM."""
    body = _HEADER.sub("", h.get("content") or h.get("text") or "", count=1)
    return bool(body) and fold(body).strip(" .:") == fold(h.get("title") or "").strip(" .:")


def demote_title_only(hits: list[dict]) -> list[dict]:
    """Mảnh chỉ có tiêu đề xếp ngay sau mảnh nội dung cuối của cùng bài (nếu bài có mảnh nội dung trong danh sách),
    để diversify (câu liệt kê: 1 mảnh / bài) chọn mảnh nội dung. Bài chỉ có mảnh tiêu đề thì giữ nguyên chỗ."""
    out = list(hits)
    for h in [h for h in hits if _title_only(h)]:
        same = [i for i, x in enumerate(out) if _doc_key(x) == _doc_key(h) and not _title_only(x)]
        if same and same[-1] > out.index(h):
            out.remove(h)
            out.insert(same[-1], h)        # sau khi bỏ h, chỉ số mảnh cuối lùi 1 → chèn đúng sau nó
    return out


def dominant_doc(hits: list[dict], min_hits: int, window: int = 10):
    """Bài của hit đầu nếu nó chiếm ≥ `min_hits` trong `window` hit đầu (thứ tự RRF, trước diversify) → câu hỏi nhắm
    đúng bài đó; None nếu không có bài nào áp đảo hoặc min_hits ≤ 0."""
    if min_hits <= 0 or not hits:
        return None
    key = _doc_key(hits[0])
    return key if sum(_doc_key(h) == key for h in hits[:window]) >= min_hits else None


def diversify(hits: list[dict], top_k: int, per_doc: int, dominant=None, dominant_max: int = 0) -> list[dict]:
    """D27: top k không bị một bài chiếm hết — mỗi `document_id` tối đa `per_doc` đoạn trong top k, giữ thứ tự RRF;
    đoạn bị đẩy ra xếp sau (không mất: thiếu bài khác thì chúng lấp chỗ). Đoạn quanh ảnh người dùng gửi (`i2i-doc`)
    không tính giới hạn (U4 cố ý lấy nhiều đoạn của một bài). Bài áp đảo (`dominant`, xem dominant_doc) được tối đa
    `dominant_max` đoạn."""
    if per_doc <= 0:
        return hits
    head: list[dict] = []
    rest: list[dict] = []
    seen: dict = {}
    for h in hits:
        key = _doc_key(h)
        cap = max(per_doc, dominant_max) if dominant is not None and key == dominant else per_doc
        if len(head) < top_k and (h.get("via") == "i2i-doc" or seen.get(key, 0) < cap):
            head.append(h)
            seen[key] = seen.get(key, 0) + 1
        else:
            rest.append(h)
    return head + rest


def _scope_media(hits: list[dict], text_hits: list[dict], qf) -> list[dict]:
    """Khi có filter, ghim mỗi ảnh dùng chung vào một bài thực sự khớp toàn bộ điều kiện."""
    from qdrant_client.models import FieldCondition, Filter, MatchAny
    from sict_crawler.service.retrieval import router

    if qf is None:
        return hits
    text_docs = {str(hit.get("document_id")): hit for hit in reversed(text_hits)}
    validated = {}
    output = []
    for hit in hits:
        if hit.get("kind") == "media_caption":
            # Caption là point của đúng một bài, đã lọc tại Qdrant.
            output.append(hit)
            continue
        ids = tuple(dict.fromkeys(int(d) for d in router._docs_of(hit) if d.isdigit()))
        if not ids:
            continue
        if ids not in validated:
            doc = next((doc for doc in text_docs.values() if doc.get("document_id") in ids), None)
            if doc is None:
                doc_filter = Filter(must=[FieldCondition(key="document_id", match=MatchAny(any=list(ids)))])
                docs = vector_store.scroll_text(vector_store._and(qf, doc_filter), limit=1,
                                                collection=get_settings().qdrant.collection_text)
                doc = docs[0] if docs else None
            validated[ids] = doc
        doc = validated[ids]
        if doc:
            # Tiêu đề/caption tổng hợp của point ảnh có thể đến từ lần xuất hiện khác.
            output.append({**hit, "document_id": doc["document_id"], "doc_id": doc["document_id"],
                           "page_url": doc["url"], "page_urls": [doc["url"]],
                           "title": doc.get("title", ""), "caption": "", "section": doc.get("section"),
                           "published_at": doc.get("published_at")})
    return output


def _search_media(tvec, ivec, qf, limit, wants_video):
    from qdrant_client.models import FieldCondition, Filter, MatchValue

    cfg = get_settings().qdrant
    image_filter, caption_filter = qf, qf
    if wants_video:
        image_filter = vector_store._and(qf, Filter(must=[
            FieldCondition(key="kind", match=MatchValue(value="video_frame"))]))
        caption_filter = vector_store._and(qf, Filter(must=[
            FieldCondition(key="media_kind", match=MatchValue(value="video"))]))

    def images(vec, modality, flt):
        return [{**hit, "modality": modality, "raw_score": hit["score"]}
                for hit in vector_store.search_images(vec, limit=limit, query_filter=flt)]

    def captions():
        try:
            return [{**hit, "modality": "caption", "raw_score": hit["score"]}
                    for hit in vector_store.search_text(tvec, limit=limit, query_filter=caption_filter,
                                                        collection=cfg.collection_ocr)]
        except Exception:
            _LOG.warning("retrieval_caption_search_unavailable", exc_info=True)
            return []

    calls = []
    if ivec is not None:
        calls.append(lambda: images(ivec, "i2i", image_filter))
    if tvec is not None:
        calls.extend((lambda: images(tvec, "clip", image_filter), captions))
    return [hit for part in vector_store.parallel(calls) for hit in part]


def _context_hits(text_hits, media_hits, ivec, qf, route, top_k, settings):
    from sict_crawler.service.retrieval.query_rewriter import dedupe_hits

    # Một đoạn gần ảnh khớp nhất có thể chứa nội dung ngoài phần caption.
    linked = _linked_doc_hits(ivec, media_hits[:1], qf, text_hits) if ivec is not None else []
    selected = dedupe_hits(linked + text_hits)[:top_k]
    if route.list_question and settings.list_neighbor_docs and top_k > 1:
        anchors = [h for h in selected[:settings.list_neighbor_docs]
                   if not re.search(r"(?m)^\s*(?:[|*-]|\d+[.)]\s)", h.get("content") or "")]
        neighbors = list_neighbors(anchors, settings.list_neighbor_docs, qf=qf)[:min(2, top_k - 1)]
        selected = dedupe_hits(selected[:top_k - len(neighbors)] + neighbors + selected)[:top_k]
    return selected


def retrieve(question: str, top_k: int = 5,
             query_image_b64: str | None = None, filters: dict | None = None, *,
             route_override=None, ocr_text: str = "", original_question: str | None = None):
    """Một truy vấn chữ, thêm tín hiệu ảnh khi có, trả riêng nguồn chữ và media."""
    from sict_crawler.service.retrieval import accent, query_rewriter, router

    cfg = get_settings()
    rc, settings = cfg.router, cfg.retrieval
    f = F.from_request(filters)
    qf = F.to_qdrant(f)
    q0 = question.strip()
    intent = q0 if original_question is None else original_question
    query = "\n".join(part for part in (q0, ocr_text) if part)
    identity = json.dumps([q0, intent, ocr_text, _image_tag(query_image_b64)], ensure_ascii=False)
    ck = query_cache_key(identity, top_k, f.cache_key())
    if route_override is None and (cached := cache.get(ck)):
        try:
            data = json.loads(cached)
            return ([Source(**s) for s in data["text"]], [Source(**s) for s in data["media"]],
                    router.Route(**data["route"]))
        except (ValueError, KeyError, TypeError):
            pass

    if q0:
        route = route_override or router.classify_rules(intent, has_image=bool(query_image_b64))
    else:
        route = route_override or router.Route(media="required", source="image")
    if query_image_b64 and route.media == "none" and not route.oos:
        route.media = "optional"
    if not query_image_b64 and route.media == "optional" and route_override is None:
        route.media = "none"
    route.list_question = router.is_list_question(intent)
    route.inputs = [name for name, value in (("text", q0), ("image", query_image_b64)) if value]
    if route.oos:
        return [], [], route

    image_future = (_STAGE_POOL.submit(contextvars.copy_context().run, _query_image_vec, query_image_b64)
                    if query_image_b64 else None)
    # Một yêu cầu chỉ đích danh mục + "mới nhất" có thứ tự theo ngày.
    inferred = F.infer(intent) if intent and not query_image_b64 else None
    latest = inferred if inferred and inferred.latest else None
    restored = accent.maybe_restore(query) if query and not latest and settings.restore_accents else None
    tvec = embedder.embed_query(restored or query) if query and not latest else None
    ivec = image_future.result() if image_future else None
    route.image_status = ("ok" if ivec is not None else "embedding_failed") if image_future else "none"
    limit = max(2 * top_k, 10)
    n_media = router.media_cap(route, top_k, rc.optional_max, rc.none_max)
    # Ảnh OCR bổ trợ tìm chữ; câu chỉ có ảnh vẫn ưu tiên so khớp ảnh trực tiếp.
    media_future = (_STAGE_POOL.submit(_search_media, tvec if q0 else None, ivec, qf, limit, route.wants_video)
                    if n_media and route.media != "none" else None)

    def dense(vector, via):
        hits = vector_store.search_text(vector, limit=limit, query_filter=qf,
                                        collection=cfg.qdrant.collection_text)
        return [{**hit, "dense_score": hit["score"], "via": via} for hit in hits
                if hit.get("kind") != "media_caption" and (via != "i2t" or hit["score"] >= rc.i2t_min)]

    def bm25():
        try:
            return [hit for hit in vector_store.search_sparse(query, limit=limit, query_filter=qf,
                                                              collection=cfg.qdrant.collection_text)
                    if hit.get("kind") != "media_caption"]
        except Exception:
            _LOG.warning("retrieval_bm25_unavailable", exc_info=True)
            return []

    if latest:
        hits = [{**hit, "via": "latest"} for hit in
                vector_store.latest_text(latest.prefer_sections, limit=top_k, query_filter=qf)]
    else:
        calls = []
        if tvec is not None:
            calls.append(lambda: dense(tvec, "text"))
        if sparse.tokens(query):
            calls.append(bm25)
        if ivec is not None:
            calls.append(lambda: dense(ivec, "i2t"))
        hits = query_rewriter._rrf(*vector_store.parallel(calls))
    per_doc = 1 if route.list_question else settings.per_doc_max
    ranked = diversify(hits, top_k, per_doc)
    top_text = ranked[:min(top_k, rc.optional_top_docs)]

    kept = []
    if n_media:
        candidates = media_future.result() if media_future else []
        ids = [h.get("document_id") for h in top_text]
        top_ids = {str(doc) for doc in ids}
        coupled_hit = any(top_ids.intersection(router._docs_of(hit)) and router.passes(
            hit, rc.t2i_min, rc.t2c_min, rc.i2i_min, rc.i2t_min) for hit in candidates)
        if tvec is not None and top_ids and not route.wants_video and not coupled_hit:
            candidates += _doc_media(tvec, ids, DOC_MEDIA_LIMIT, qf)
        candidates = _scope_media(candidates, top_text, qf)
        kept = router.gate(route, top_text, candidates, top_k, rc.t2i_min, rc.t2c_min,
                           rc.optional_max, rc.i2i_min, rc.i2t_min, rc.none_max, question=intent)
        # Với ảnh khớp trực tiếp, caption theo đúng lần xuất hiện cung cấp chữ OCR/phụ đề.
        kept = [_with_media_caption(hit, qf) if hit.get("modality") == "i2i" else hit for hit in kept]

    text_hits = _context_hits(ranked, kept, ivec, qf, route, top_k, settings)
    tsrcs, msrcs = text_sources(text_hits), media_sources([_as_media(hit) for hit in kept])
    route.outputs = [name for name, value in (("text", tsrcs), ("image", msrcs)) if value]
    if route_override is None and route.image_status != "embedding_failed":
        cache.put(ck, json.dumps({
            "text": [source.model_dump() for source in tsrcs],
            "media": [source.model_dump() for source in msrcs],
            "route": route.to_dict(),
        }).encode(), QUERY_TTL)
    return tsrcs, msrcs, route


def _with_media_caption(hit: dict, qf) -> dict:
    from qdrant_client.models import FieldCondition, Filter, MatchValue
    from sict_crawler.service.retrieval import router

    docs = router._docs_of(hit)
    field = "video_key" if hit.get("video_key") else "media_key"
    if not docs or not docs[0].isdigit() or not hit.get(field):
        return hit
    flt = Filter(must=[FieldCondition(key=field, match=MatchValue(value=hit[field])),
                       FieldCondition(key="document_id", match=MatchValue(value=int(docs[0])))])
    try:
        caps = vector_store.scroll_text(vector_store._and(qf, flt), limit=1,
                                        collection=vector_store.ocr_collection())
    except Exception:
        return hit
    if not caps:
        return {**hit, "block_idx": None}
    caption = caps[0]
    return {**hit, "caption": caption.get("caption") or hit.get("caption"), "page_url": caption.get("page_url") or hit.get("page_url"),
            "heading_path": caption.get("heading_path"), "block_idx": caption.get("block_idx")}
