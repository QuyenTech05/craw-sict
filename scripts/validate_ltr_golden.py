"""Kiểm tra cấu trúc và đối chiếu bằng chứng LTR với export Qdrant v3."""
import argparse
import collections
import json
from pathlib import Path

from build_ltr_golden_v1 import QUOTAS, COLLECTIONS, load, normalized, clean, safe

def validate(dataset, export_dir):
    rows = load(dataset)
    by_id = {r["query_id"]: r for r in rows}
    assert len(rows) == len(by_id) == 1000
    assert collections.Counter(r["category"] for r in rows) == QUOTAS
    assert len({normalized(r["question"]) for r in rows}) == len(rows)
    index = {
        collection: {r["id"]: r["payload"] for r in load(export_dir / f"ltr_{kind}_points.jsonl")}
        for kind, collection in COLLECTIONS.items()
    }
    image_keys, video_frames, groups = set(), set(), {}
    for r in rows:
        assert safe(r["question"])
        assert "features" not in r and "label" not in r
        cat = r["category"]
        refs = r["evidence"]
        if cat == "audio":
            assert r["status"] == "blocked" and not refs and r["answerable"] is None
            assert r["blocked_reason"] == "no_audio_assets_or_audio_index"
        elif cat == "ambiguous_oos":
            assert not refs and r["expected_behavior"] in ("clarify", "out_of_scope")
        else:
            assert r["status"] == "draft" and refs and r["answerable"] is True
        if cat in ("multi_hop", "list"):
            assert len({e["document_id"] for e in refs}) >= (3 if cat == "list" else 2)
        for e in refs:
            p = index[e["collection"]][e["point_id"]]
            assert e["document_id"] == p.get("document_id")
            assert e["title"] == clean(p.get("title"))
            assert e["url"] == p.get("url")
            if e["collection"] == COLLECTIONS["text"]:
                assert e["chunk_id"] == p.get("chunk_id")
                assert e["published_at"] == p.get("published_at")
            else:
                assert e["media_key"] == p.get("media_key")
                if cat == "image":
                    assert p["kind"] == "image"
                    assert e["media_key"] not in image_keys
                    image_keys.add(e["media_key"])
                if cat == "video":
                    assert p["kind"] == "video_frame"
                    key = (e["video_key"], e["timestamp"])
                    assert key == (p["video_key"], p["timestamp"])
                    assert key not in video_frames
                    video_frames.add(key)
            doc_ids = e["document_id"]
            for d in doc_ids if isinstance(doc_ids, list) else [doc_ids]:
                if d is not None:
                    assert groups.setdefault(d, r["group_id"]) == r["group_id"]
        if r.get("variant_of"):
            original = by_id[r["variant_of"]]
            assert original["evidence"] == refs
            assert original["group_id"] == r["group_id"]
            assert original["reference"] == r["reference"]
        if r["generation_method"] == "field_extraction":
            p = index[refs[0]["collection"]][refs[0]["point_id"]]
            assert r["reference"] in clean(p["content"])
    assert len(image_keys) == len(video_frames) == 60
    print("PASS: 1000 query IDs, 1000 câu duy nhất, đủ 11 quota.")
    print("PASS: 910 câu có nguồn thật, 50 câu kiểm tra từ chối/làm rõ, 40 audio blocked.")
    print("PASS: 60 media_key ảnh, 60 cặp video_key/timestamp,",
          len({k for k, _ in video_frames}), "video.")
    print("PASS: mọi point/chunk/media ID đối chiếu được với export; nhóm nguồn/biến thể nhất quán.")
    print("Phương pháp:", dict(collections.Counter(r["generation_method"] for r in rows)))
    print("Nhóm:", len({r["group_id"] for r in rows}))
    # Cảnh báo trùng câu chính xác với bộ đánh giá đã tồn tại.
    queries = {normalized(r["question"]) for r in rows}
    for path in sorted(Path("eval").glob("*.jsonl")):
        if path == dataset or path.name.startswith("ltr_"):
            continue
        overlap = queries & {normalized(r["question"]) for r in load(path) if isinstance(r, dict) and isinstance(r.get("question"), str)}
        if overlap:
            print(f"REVIEW: {path.name}: {len(overlap)} câu trùng nguyên văn, loại khỏi train khi chia tập.")
    return rows

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("eval/ltr_golden_v1.jsonl"))
    parser.add_argument("--export-dir", type=Path, default=Path("/tmp"))
    args = parser.parse_args()
    validate(args.dataset, args.export_dir)
