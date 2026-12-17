"""Dựng bằng chứng dạng chữ từ một kết quả truy xuất và đánh giá mức đủ bằng chứng."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore
from urllib.parse import urlsplit

from sict_crawler.core import sparse
from sict_crawler.core.config import get_settings
from sict_crawler.core.sparse import question_terms
from sict_crawler.core.text import fold
from sict_crawler.service.retrieval import query_rewriter, retriever, sources


# Giới hạn cả hàng đợi: shadow không được làm chậm hay giữ vô hạn request thật.
_shadow_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="route-shadow")
_shadow_slots = BoundedSemaphore(8)
_shadow_log = logging.getLogger("sict.router.shadow")


def _submit_shadow(question: str, has_image: bool, route) -> None:
    if not _shadow_slots.acquire(blocking=False):
        return
    # Chỉ giữ giá trị thuần, không chia sẻ Route mutable với luồng trả response.
    rules = {"media": getattr(route, "media", None), "wants_file": bool(getattr(route, "wants_file", False)), "oos": False}
    def work():
        try:
            from sict_crawler.service.retrieval import vlm
            normalized = question
            if get_settings().retrieval.restore_accents:
                from sict_crawler.service.retrieval import accent
                normalized = accent.maybe_restore(question) or question
            normalized = query_rewriter._rule_rewrite(normalized)
            decision = vlm.route_intent(normalized, has_image)
            key = hashlib.sha256((question + "\0" + str(has_image)).encode()).hexdigest()
            _shadow_log.warning("shadow_route %s", json.dumps({"key": key, "rules": rules, "llm": decision}, ensure_ascii=False))
        except Exception:
            _shadow_log.exception("shadow router thất bại")
        finally:
            _shadow_slots.release()
    try:
        _shadow_pool.submit(work)
    except Exception:
        _shadow_slots.release()
        _shadow_log.exception("không thể xếp shadow router")


def evidence(question: str, tsrcs: list, msrcs: list, context: str) -> dict:
    """Cờ "đủ bằng chứng" bằng luật (thay LLM chấm, D27) → {sufficient, cosine, cover, reason}.

    Chỉ là tín hiệu thô (không biết danh sách còn thiếu mục nào — không bộ chấm nào biết khi chỉ thấy ngữ cảnh), nhưng
    ổn định, đo được và không đổi theo LLM. Truy vấn chỉ có ảnh: đủ khi có nguồn."""
    if not (tsrcs or msrcs):
        return {"sufficient": False, "cosine": None, "cover": 0.0, "reason": "không có nguồn"}
    if not question.strip():
        # 2026-11-10 (chủ duyệt): chỉ ảnh + câu "người này là ai" — đủ CHỈ khi có ít nhất một ảnh khớp
        # (via=i2i, đã lọc i2i_min ở retriever) hoặc một đoạn chữ của bài chứa ảnh đó (i2i-doc).
        # Không có gì đạt ngưỡng → không đủ, để câu trả lời rơi nhánh "không tìm thấy".
        has_i2i = any(getattr(s, "via", None) == "i2i" for s in msrcs)
        has_i2i_doc = any(getattr(s, "via", None) == "i2i-doc" for s in tsrcs)
        if has_i2i or has_i2i_doc:
            return {"sufficient": True, "cosine": None, "cover": None, "reason": "chỉ ảnh, có nguồn khớp"}
        if tsrcs or msrcs:
            return {"sufficient": False, "cosine": None, "cover": 0.0,
                    "reason": "chỉ ảnh, không ảnh/chữ nào đạt ngưỡng"}
        return {"sufficient": False, "cosine": None, "cover": 0.0, "reason": "không có nguồn"}
    cfg = get_settings().retrieval
    cos = max((s.cosine for s in tsrcs + msrcs if s.cosine is not None), default=None)
    # 2026-11-10: top-1 cosine (chỉ nguồn CHỮ, media không phải bằng chứng câu hỏi) dưới weak_top_cosine
    # → nguồn chỉ liên quan một phần; vẫn trả lời nhưng sufficient=False để UI hiện ghi chú.
    top_cos = max((s.cosine for s in tsrcs if s.cosine is not None), default=None)
    terms = question_terms(question)
    have = set(sparse.tokens(context))
    cover = round(sum(t in have for t in terms) / len(terms), 3) if terms else 1.0
    # cụm tên riêng (2026-11-05): "phạm / văn / tùng" rải ở 3 bài khác nhau vẫn cho cover 1,0 — tên người chỉ là bằng
    # chứng khi đứng NGUYÊN cụm trong ngữ cảnh (so chuỗi bỏ dấu, cùng name_phrases với nhánh truy xuất)
    fctx = " ".join(fold(context).split())
    missing = [p for p in query_rewriter.name_phrases(question) if " ".join(fold(p).split()) not in fctx]
    low = [x for x, bad in (("cosine", cos is not None and cos < cfg.min_cosine),
                            ("từ khoá", cover < cfg.min_term_cover),
                            ("đoạn đầu yếu", top_cos is not None and cfg.weak_top_cosine > 0
                             and top_cos < cfg.weak_top_cosine),
                            ("tên riêng " + ", ".join(missing), bool(missing))) if bad]
    return {"sufficient": not low, "cosine": None if cos is None else round(cos, 3), "cover": cover,
            "reason": ("thấp: " + ", ".join(low)) if low else "ok"}


def _unpack(res) -> tuple[list, list, object]:
    """retrieve → (text, media[, route]). Hỗ trợ cả bản cũ trả 2 phần tử (test/mock)."""
    return res[0], res[1], (res[2] if len(res) > 2 else None)


PARTIAL_CONTEXT_NOTE = "(Lưu ý: tài liệu tìm được chỉ liên quan một phần, câu trả lời có thể chưa đầy đủ.)\n\n"
_VALUE_REQUEST = re.compile(r"\b(?:bao nhieu|gia tri|so lieu|may|phan tram|ti le|ty le)\b")
_VALUES = re.compile(r"(?<![\w/])\d+(?:[.,]\d+)?(?:\s*%)?(?![\w/])")


def run(question: str, top_k: int = 5,
        query_image_b64: str | None = None, filters: dict | None = None, *,
        ocr: dict | None = None, original_question: str | None = None) -> dict:
    """Hai endpoint dùng cùng lượt truy xuất, cùng context và cùng quy tắc bằng chứng."""
    ocr_text = (ocr or {}).get("text", "")
    state = _retrieve_step(question, top_k, query_image_b64, filters, ocr_text=ocr_text,
                           original_question=original_question)
    result = _validate_step(question, state, ocr_text)
    ocr_verified = result.pop("_ocr_verified", False)
    if ocr is not None:
        if ocr_verified:
            ocr = {**ocr, "status": "ok", "source_verified": True}
        result["ocr"] = ocr
    return result


def _retrieve_step(question, top_k, query_image_b64, filters, route_override=None, *, ocr_text="", original_question=None):
    kwargs = {"ocr_text": ocr_text} if ocr_text else {}
    if original_question is not None:
        kwargs["original_question"] = original_question
    if route_override is not None:
        kwargs["route_override"] = route_override
    tsrcs, msrcs, route = _unpack(retriever.retrieve(question, top_k, query_image_b64, filters, **kwargs))
    cfg = get_settings().llm
    if (question.strip() and cfg.router_mode != "hybrid" and not cfg.rewrite_query
            and (cfg.router_shadow or cfg.router_mode == "shadow")):
        try:
            _submit_shadow(question, bool(query_image_b64), route)
        except Exception:
            _shadow_log.exception("không thể khởi tạo shadow router")
    return {"tsrcs": tsrcs, "msrcs": msrcs, "route": route, "attempts": 1,
            "log": [f"attempt1: top_k={top_k}"]}


def _has_value_evidence(tsrcs, msrcs, char_limit):
    matched = {source.parent_url for source in msrcs if source.via == "i2i" and source.parent_url}
    descriptions = [sources.media_text(source)[:char_limit] for source in msrcs
                    if source.content and (not matched or source.parent_url in matched)]
    for source in tsrcs:
        if matched and (source.parent_url or source.url) not in matched and source.via != "i2i-doc":
            continue
        body = re.sub(r"^\s*\[[^]\n]+\]\s*", "", (source.content or source.excerpt)[:char_limit])
        if fold(body).strip() != fold(source.title).strip():
            descriptions.append(body)
    return any(not re.fullmatch(r"20\d{2}", match.group())
               for text in descriptions for match in _VALUES.finditer(text))


def _ocr_evidence(ocr_text, tsrcs, char_limit):
    local = []
    for source in tsrcs:
        try:
            url = urlsplit(source.parent_url or source.url)
        except ValueError:
            continue
        if url.scheme in {"http", "https"} and url.hostname == "sict.haui.edu.vn":
            local.append(source)
    excerpts = [(source.content or source.excerpt)[:char_limit] for source in local]
    return bool(local and evidence(ocr_text, local, [], "\n".join(excerpts))["sufficient"])


def _validate_step(question, state, ocr_text=""):
    tsrcs, msrcs, route = state["tsrcs"], state["msrcs"], state["route"]
    log = list(state["log"])
    llm = get_settings().llm
    budget = llm.list_context_chars if getattr(route, "list_question", False) else llm.context_chars
    budget = max(0, budget - len(PARTIAL_CONTEXT_NOTE.encode()))
    outside = getattr(route, "oos", False)
    if outside:
        tsrcs, msrcs = [], []

    supplemental = ""
    if ocr_text and not outside:
        available = min(llm.source_chars, budget // 4 if tsrcs or msrcs else budget)
        supplemental = ("\n\n[Chữ OCR từ ảnh người dùng, chưa được xác minh trên SICT]\n"
                        + ocr_text).encode()[:available].decode(errors="ignore")
    tsrcs, msrcs, ctx, char_limit = sources.fit_context(
        tsrcs, msrcs, context_chars=budget - len(supplemental.encode()),
        media_first=getattr(route, "media", None) == "required")

    ev = evidence(question, tsrcs, msrcs, ctx)
    ocr_ev = bool(ocr_text and _ocr_evidence(ocr_text, tsrcs, char_limit))
    if not question.strip() and ocr_ev:
        ev = {**ev, "sufficient": True, "reason": "chữ OCR khớp nguồn"}
    if outside:
        ev = {**ev, "sufficient": False, "reason": "ngoài phạm vi"}
    elif (route and ("image" in route.inputs or msrcs) and _VALUE_REQUEST.search(fold(question))
          and not _has_value_evidence(tsrcs, msrcs, char_limit)):
        ev = {**ev, "sufficient": False, "reason": "chưa có số liệu trong nguồn chữ"}
    note = None
    if route is not None:
        if route.media == "required" and not msrcs:
            ev = {**ev, "sufficient": False, "reason": "không tìm thấy ảnh/video phù hợp"}
            note = "Không tìm thấy ảnh/video phù hợp với câu hỏi."
        route.outputs = [name for name, value in (("text", tsrcs), ("image", msrcs)) if value]
    log.append(f"evidence: {ev}")
    result = _result(tsrcs, msrcs, (ctx + supplemental).strip(), state["attempts"],
                     ev["sufficient"], log, route, note)
    if ocr_ev and not outside:
        result["_ocr_verified"] = True
    return result


def _run_linear(question, top_k, query_image_b64, filters, route_override=None):
    state = _retrieve_step(question, top_k, query_image_b64, filters, route_override)
    return _validate_step(question, state)


def validate(question: str, tsrcs: list, msrcs: list, ctx: str, ev: dict, route) -> tuple[list, list, str | None, object]:
    """Gom hậu kiểm sau truy xuất vào 1 điểm (Phase 1) — luật C + note AC-R9.

    Trả (tsrcs, msrcs, media_note, route). `sufficient` False → chỉ giữ media gắn với bài chữ đứng
    đầu (router.supported_media); media rỗng + câu đòi media → note + bỏ `image` khỏi outputs.
    Phase 3+ ghép thêm validator (file thật, citation) tại đây, không rải trong `run`."""
    from sict_crawler.service.retrieval import router as _router

    note = None
    if not ev.get("sufficient") and msrcs:
        allow_independent = (get_settings().retrieval.planner_mode == "candidate"
                             and getattr(route, "media", None) == "required")
        msrcs = _router.supported_media(msrcs, tsrcs, get_settings().router.optional_top_docs,
                                        bool(getattr(route, "wants_video", False)),
                                        allow_independent=allow_independent)
        if route is not None and not msrcs:
            route.outputs = [x for x in (getattr(route, "outputs", None) or []) if x != "image"]
    if route is not None and route.media == "required" and not msrcs:
        note = "Không tìm thấy ảnh/video phù hợp với câu hỏi."  # AC-R9: rỗng + ghi chú, không ảnh sai
    return tsrcs, msrcs, note, route


def _result(tsrcs, msrcs, ctx, attempts, sufficient, log, route, note: str | None = None) -> dict:
    mode = route.media if route else None
    return {"text": tsrcs, "media": msrcs, "context": ctx, "attempts": attempts,
            "sufficient": sufficient, "log": log, "media_mode": mode,
            "wants_file": route.wants_file if route else None, "media_note": note,
            "inputs": list(getattr(route, "inputs", []) or []),
            "outputs": list(getattr(route, "outputs", []) or []),
            "image_status": getattr(route, "image_status", "none"),
            "entities": list(getattr(route, "entities", []) or []),
            "list_question": bool(getattr(route, "list_question", False)),
            "graph_facts": list(getattr(route, "facts", []) or []),
            "oos": bool(getattr(route, "oos", False))}
