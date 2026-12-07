"""Hồi quy mở rộng parent từ các chunk v3, Qdrant chạy trong bộ nhớ."""
from unittest.mock import Mock

import pytest
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, FieldCondition, Filter, MatchValue, PointStruct, VectorParams

from sict_crawler.core.config import get_settings
from sict_crawler.repository import vector_store
from sict_crawler.service.retrieval import parent_context, sources


@pytest.fixture
def local_qdrant(monkeypatch):
    client = QdrantClient(':memory:')
    monkeypatch.setattr(vector_store, '_client', client)
    q = get_settings().qdrant
    for collection in (q.collection_text, q.collection_ocr):
        client.create_collection(collection, vectors_config=VectorParams(size=2, distance=Distance.COSINE))
    yield client
    client.close()


def _child(idx, content, *, doc=1, heading=None, page=None, year=2026):
    hit = dict(document_id=doc, idx=idx, chunk_id=f'{doc}-{idx}', url=f'https://example.test/{doc}',
               title='Học phí', kind='text', score=.8, content=content, year=year,
               heading_path=heading if heading is not None else ['Học phí'], block_range=[idx, idx])
    if page is not None:
        hit['page'] = page
    return hit


def _insert(client, collection, hits):
    client.upsert(collection, [PointStruct(id=i, vector=[1., 0.], payload=h)
                               for i, h in enumerate(hits)])


def test_parent_expansion_respects_filters_boundaries_and_ranking(local_qdrant):
    q = get_settings().qdrant
    child = _child(2, 'Mức học phí')
    sibling = _child(3, 'Chi tiết học kỳ')
    other_section = _child(1, 'Mục khác', heading=['Học bổng'])
    beyond_boundary = _child(0, 'Không được vượt qua mục khác')
    wrong_year = _child(4, 'Thông tin năm cũ', year=2025)
    wrong_doc = _child(3, 'Tài liệu khác', doc=2)
    _insert(local_qdrant, q.collection_text, [child, sibling, other_section, beyond_boundary, wrong_year, wrong_doc])
    flt = Filter(must=[FieldCondition(key='year', match=MatchValue(value=2026))])
    result = parent_context.expand([child], flt, max_chars=100)
    assert result[0]['content'] == 'Mức học phí\n\nChi tiết học kỳ'
    assert {k: v for k, v in result[0].items() if k != 'content'} == {k: v for k, v in child.items() if k != 'content'}
    assert sources.text_sources(result)[0].cite == sources.text_sources([child])[0].cite
    assert parent_context.expand([child, sibling], flt, max_chars=100) == [child, sibling]
    assert len(parent_context.expand([child], flt, max_chars=18)[0]['content']) == 18


def test_parent_pdf_page_and_unheaded_section(local_qdrant):
    q = get_settings().qdrant
    child = _child(1, 'Dòng đầu', page=1)
    adjacent = _child(2, 'Trang 2', page=2)
    prev = _child(0, 'Cùng trang', page=1)
    unheaded = _child(1, 'Mở đầu', doc=2, heading=[])
    unheaded_next = _child(2, 'Nội dung', doc=2, heading=[])
    _insert(local_qdrant, q.collection_text, [child, adjacent, prev, unheaded, unheaded_next])
    results = parent_context.expand([child, unheaded], max_chars=100)
    assert results[0]['content'] == 'Dòng đầu\n\nCùng trang'
    assert results[1]['content'] == 'Mở đầu\n\nNội dung'


def test_parent_read_failure_returns_original(monkeypatch):
    monkeypatch.setattr(vector_store, 'scroll_text', Mock(side_effect=RuntimeError('unavailable')))
    hits = [_child(1, 'Mức học phí')]
    assert parent_context.expand(hits) == hits


def test_lexical_fallback_expands_parent(local_qdrant, monkeypatch):
    from sict_crawler.service.retrieval import agent

    child = _child(1, 'Mức học phí')
    sibling = _child(2, 'Chi tiết học kỳ')
    _insert(local_qdrant, get_settings().qdrant.collection_text, [child, sibling])
    monkeypatch.setattr(vector_store, 'keyword_search', lambda *a, **k: [child])
    text, media = agent._lexical_fallback('học phí', 5)
    assert not media and len(text) == 1
    assert text[0].content == 'Mức học phí\n\nChi tiết học kỳ'
    assert text[0].cite == sources.text_sources([child])[0].cite


def test_parent_budget_matches_context(monkeypatch):
    cfg = get_settings().llm
    monkeypatch.setattr(cfg, 'source_chars', 2200)
    monkeypatch.setattr(cfg, 'context_chars', 6000)
    monkeypatch.setattr(cfg, 'list_context_chars', 10000)
    assert parent_context.source_budget(5) == 1200
    assert parent_context.source_budget(5, list_question=True) == 2000
    assert parent_context.source_budget(1) == 2200
    assert parent_context.source_budget(100) == sources.MIN_SOURCE_CHARS
