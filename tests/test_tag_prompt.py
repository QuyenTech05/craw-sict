"""TAG chỉ đổi biểu diễn evidence khi sinh câu trả lời, không đổi nguồn truy xuất."""
import re
from html import unescape

import pytest

from sict_crawler.core.config import LlmConfig, get_settings
from sict_crawler.model.schemas import Source
from sict_crawler.service.retrieval import prompt_cache, sources, vlm


def _fixture_context():
    text = Source(url="https://sict.haui.edu.vn/a", title="Thông báo", kind="file", score=1,
                  cite="Thông báo — trang 3", published_at="2026-12-01",
                  content="Hạn cuối: 20/12/2026. [Bảng: NĂM 2026] HaUI. <title>chữ gốc</title> & dữ liệu.")
    media = Source(url="https://sict.haui.edu.vn/b", title="Sự kiện", kind="image", score=1,
                   content="Chữ OCR 22/12/2026", published_at="2026-12-02")
    return sources.build_context([text], [media], media_first=True)


def test_tag_preserves_evidence_citations_and_media_order():
    raw = _fixture_context() + "\n\n" + "Dữ liệu bổ sung. " * 500
    tagged = sources.tag_context(raw)
    assert unescape(re.sub(r"</?\w+>", "", tagged)) == raw
    assert tagged.index("[2] (image)") < tagged.index("[1] (file)")
    assert "<page>trang 3</page>" in tagged
    assert "<published>01/12/2026</published>" in tagged
    assert "<deadline>Hạn cuối: 20/12/2026</deadline>" in tagged
    assert "<table>[Bảng: NĂM 2026]</table>" in tagged
    assert "<entity>HaUI</entity>" in tagged
    assert "<ocr>chữ đọc từ ảnh (OCR, có thể sai): Chữ OCR 22/12/2026</ocr>" in tagged
    assert "&lt;title&gt;chữ gốc&lt;/title&gt;" in tagged


def test_tag_budget_and_user_ocr():
    raw = "[1] (text) Thông báo\n" + "Hạn cuối: 20/12/2026. " * 500
    tagged = sources.tag_context(raw)
    assert 0 < len(tagged) - len(raw) <= sources.TAG_MAX_ADDED_CHARS
    assert re.sub(r"</?\w+>", "", tagged) == raw
    raw = "[Chữ OCR từ ảnh người dùng, chưa được xác minh trên SICT]\nHạn cuối: 20/12/2026"
    tagged = sources.tag_context(raw)
    assert tagged == f"<user_ocr>{raw}</user_ocr>"


def test_modes_use_same_context_and_isolate_answer_cache(monkeypatch):
    raw = _fixture_context()
    llm = get_settings().llm
    prompts, keys = {}, set()
    for mode in ("baseline", "tag", "compact_tag"):
        monkeypatch.setattr(llm, "answer_prompt_mode", mode)
        prompts[mode] = vlm.answer_prompt("Khi nào?", raw)
        keys.add(prompt_cache.prompt_cache_key("Khi nào?", "", raw, "index"))
    assert len(keys) == 3
    assert prompts["baseline"] == f"{vlm.ANSWER_RULES}\n\nNgữ cảnh:\n{raw}\n\nCâu hỏi: Khi nào?"
    assert prompts["tag"].startswith(vlm.ANSWER_RULES)
    assert prompts["tag"].split("\n\nNgữ cảnh:\n")[1] == prompts["compact_tag"].split("\n\nNgữ cảnh:\n")[1]
    assert len(prompts["compact_tag"]) < len(prompts["baseline"])
    assert all(p.endswith("Câu hỏi: Khi nào?") for p in prompts.values())


def test_mode_defaults_and_env(monkeypatch):
    monkeypatch.delenv("LLM_ANSWER_PROMPT_MODE", raising=False)
    assert LlmConfig().answer_prompt_mode == "compact_tag"
    monkeypatch.setenv("LLM_ANSWER_PROMPT_MODE", "baseline")
    assert LlmConfig().answer_prompt_mode == "baseline"
    monkeypatch.setenv("LLM_ANSWER_PROMPT_MODE", "invalid")
    with pytest.raises(ValueError, match="LLM_ANSWER_PROMPT_MODE"):
        LlmConfig()
