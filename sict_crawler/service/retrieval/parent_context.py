"""Parent–Child: dựng ngữ cảnh mục/trang từ các chunk v3 đã có.

Child vẫn là đơn vị tìm kiếm, xếp hạng và trích dẫn. Parent là cửa sổ
liền kề trong cùng mục (heading_path) hoặc cùng trang của file.
"""
from __future__ import annotations

import logging
import re

from qdrant_client.models import FieldCondition, Filter, MatchAny, MatchValue

from sict_crawler.core.config import get_settings
from sict_crawler.repository import vector_store

_LOG = logging.getLogger(__name__)
_WINDOW = 2


def _key(hit: dict):
    doc, idx = hit.get("document_id"), hit.get("idx")
    if isinstance(doc, int) and isinstance(idx, int):
        return doc, idx
    return None


def _parent(hit: dict):
    # Không suy diễn ranh giới section khi metadata cũ không đủ.
    if hit.get("page") is not None:
        return ("page", hit["page"])
    if isinstance(hit.get("heading_path"), list) and hit.get("block_range") is not None:
        return ("section", tuple(hit["heading_path"]))
    return None


def _body(hit: dict) -> str:
    return hit.get("content") or hit.get("text") or ""


def _sibling_body(child: dict, sibling: dict) -> str:
    # Bỏ header bài/mục giống nhau; giữ nhãn bảng và nội dung riêng.
    left, right = _body(child), _body(sibling)
    while (a := re.match(r"^\[[^\]]+\]\s*", left)) and (b := re.match(r"^\[[^\]]+\]\s*", right)):
        if a.group().strip() != b.group().strip() or a.group().startswith("[Bảng"):
            break
        left, right = left[a.end():], right[b.end():]
    return right.strip()


def source_budget(source_count: int, list_question: bool = False) -> int:
    """Cùng ngân sách mỗi nguồn với sources.build_context."""
    from sict_crawler.service.retrieval.sources import MIN_SOURCE_CHARS

    cfg = get_settings().llm
    budget = cfg.list_context_chars if list_question else cfg.context_chars
    return max(MIN_SOURCE_CHARS, min(cfg.source_chars, budget // max(1, source_count)))


def expand(hits: list[dict], query_filter=None, *, max_chars: int | None = None) -> list[dict]:
    """Một lượt đọc payload, không nhúng lại; giữ thứ tự, điểm và metadata child."""
    budget = max_chars if max_chars is not None else get_settings().llm.source_chars
    selected = {key for h in hits if (key := _key(h)) is not None}
    wanted: dict[int, set[int]] = {}
    for hit in hits:
        key = _key(hit)
        if key is None or _parent(hit) is None or not _body(hit) or len(_body(hit)) >= budget:
            continue
        doc, idx = key
        wanted.setdefault(doc, set()).update(i for i in range(max(0, idx - _WINDOW), idx + _WINDOW + 1) if i != idx)
    if not wanted:
        return hits

    clauses = [
        Filter(must=[
            FieldCondition(key="document_id", match=MatchValue(value=doc)),
            FieldCondition(key="idx", match=MatchAny(any=sorted(indices))),
        ]) for doc, indices in wanted.items()
    ]
    flt = Filter(must=[query_filter] if query_filter else None, should=clauses)
    try:
        siblings = vector_store.scroll_text(
            flt, limit=sum(map(len, wanted.values())),
            collection=get_settings().qdrant.collection_text,
        )
    except Exception:
        _LOG.warning("parent_context_lookup_failed", exc_info=True)
        return hits

    by_key = {key: h for h in siblings if h.get("kind") != "media_caption" and (key := _key(h)) is not None}
    # Các child đã được chọn cũng dùng để kiểm tra ranh giới, nhưng không lặp vào parent khác.
    by_key.update({key: h for h in hits if (key := _key(h)) is not None})
    out = []
    used = set(selected)
    for hit in hits:
        key, parent = _key(hit), _parent(hit)
        body = _body(hit)
        if key is None or parent is None or not body or len(body) >= budget:
            out.append(hit)
            continue
        doc, idx = key
        candidates = []
        for direction in (1, -1):
            for distance in range(1, _WINDOW + 1):
                sibling_key = (doc, idx + direction * distance)
                sibling = by_key.get(sibling_key)
                if sibling is None or _parent(sibling) != parent or sibling.get("url") != hit.get("url"):
                    break
                if sibling_key not in used:
                    candidates.append((distance, direction, sibling_key, sibling))
        # Giữ child đầu tiên để context bị cắt vẫn giữ bằng chứng đã xếp hạng.
        for _, _, sibling_key, sibling in sorted(candidates, key=lambda item: (item[0], -item[1])):
            extra = _sibling_body(hit, sibling)
            remaining = budget - len(body) - 2
            if remaining <= 0:
                break
            if not extra or extra in body:
                continue
            body += "\n\n" + extra[:remaining]
            used.add(sibling_key)
        out.append({**hit, "content": body} if body != _body(hit) else hit)
    return out
