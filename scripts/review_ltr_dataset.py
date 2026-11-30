"""Rà soát relevance theo bằng chứng local, giữ nguyên provenance và split v1."""
from __future__ import annotations

import collections
import gzip
import json
import math
import re
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from export_ltr_training_v1 import canonical_url, digest, protected_keys, read_jsonl, source_keys

ROOT = Path('dataset')
QUALITY = ROOT / 'quality'
KINDS = ('text', 'image', 'video')


def dump(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def write_jsonl(path, rows):
    with path.open('w', encoding='utf-8') as out:
        for row in rows:
            out.write(json.dumps(row, ensure_ascii=False) + '\n')


def urls(items):
    return {canonical_url(u) for u in items if u}


def metadata_review(query, row, payload):
    method = query['generation_method']
    evidence = query['evidence']
    ref = query['reference']
    sources = urls([u for e in evidence for u in e.get('article_urls', [e.get('url')])])
    if method == 'publication_date':
        if urls(row['article_urls']) & sources:
            date = str(payload.get('published_at') or '')[:10]
            if date == ref:
                return 3, 'Ngày đăng đúng theo metadata của chính bài được hỏi.'
    elif method == 'image_page_metadata':
        pages = urls(payload['page_urls'])
        if pages and pages <= sources:
            return 3, 'Ảnh được index từ đúng bài viết được hỏi.'
        if pages and not pages & sources:
            return 0, 'Ảnh không thuộc bài được hỏi theo danh sách URL nguồn; chỉ xét membership.'
    elif method == 'frame_timestamp':
        if payload['video_key'] != ref['video_key']:
            return 0, 'ID video khác video được yêu cầu.'
        if abs(float(payload['timestamp']) - float(ref['timestamp'])) <= .001:
            return 3, 'ID video và mốc giây trùng metadata của frame yêu cầu.'
        return 1, 'Cùng video nhưng khác mốc giây yêu cầu.'
    elif method in ('topic_year_examples', 'cross_year_join'):
        requested = set(re.findall(r'\b(?:19|20)\d{2}\b', query['question']))
        published = str(payload.get('published_at') or '')[:4]
        if requested and re.fullmatch(r'\d{4}', published) and published not in requested:
            return 0, 'Ngày đăng nằm ngoài các năm được yêu cầu, không thể dùng làm ví dụ hợp lệ.'
        if published in requested and payload.get('title') in ref and row['candidate_id'] in {e['point_id'] for e in evidence}:
            return 2, 'Bài đúng năm và là một trong các ví dụ tham chiếu; chỉ trả lời một phần.'
    return None


def main():
    manifest = json.loads((ROOT / 'manifest.json').read_text())
    assert manifest['label_status'] == 'silver_rule', 'Chỉ áp dụng một lần lên export v1 gốc.'
    queries = json.loads((ROOT / 'golden_dataset.json').read_text())
    byid = {q['query_id']: q for q in queries}
    protected_files = manifest['source_manifest']['protected_eval_files']
    assert all(digest(Path(p)) == sha for p, sha in protected_files.items())
    protected = protected_keys([Path(p) for p in protected_files])
    snapshots = {k: {r['id']: r['payload'] for r in read_jsonl(Path(f'/tmp/ltr_{k}_points.jsonl'))} for k in ('text','image')}
    # Quyết định đọc bằng chứng trực tiếp, lưu theo ID và lý do, không lưu nội dung thô.
    blind = json.loads(Path('/tmp/ltr_blind_review_sample.json').read_text())
    extra = json.loads(Path('/tmp/ltr_blind_review_extra.json').read_text())
    primary = [(3,'Nội dung nêu trực tiếp ngày tổ chức hội thảo.'),(1,'Cùng chương trình STP nhưng sự kiện năm 2019.'),(3,'Metadata ghi đúng ngày đăng 20/04/2025.'),(0,'Bài kế hoạch việc làm năm 2022 khác sự kiện.'),(1,'Cùng hội thao nhưng là sự kiện năm 2026.'),(0,'Thông tin tuyển sinh, không xác nhận chức vụ người được hỏi.'),(3,'Hồ sơ cán bộ nêu chức vụ và đơn vị.'),(3,'Tiêu đề xác định đúng công ty và đợt tuyển Fresher 2024.'),(1,'Tuyển dụng cùng tập đoàn nhưng khác đơn vị và năm.'),(0,'Bài cuộc thi khác, không xác nhận vai trò người được hỏi.'),(2,'Bài Olympic xác định người liên hệ; còn thiếu đơn vị công tác trong hồ sơ.'),(2,'Bài tuyển dụng đúng năm, cung cấp một ví dụ.'),(0,'Ngày đăng 2026 nằm ngoài năm 2024 được hỏi.'),(0,'OCR hồ sơ tuyển dụng khác, không xác định địa điểm EMICO.'),(0,'Phiếu khảo sát sinh viên không chứa địa điểm EMICO.'),(3,'Nội dung xác nhận địa chỉ EMICO đầy đủ.')]
    secondary = [(3,'Nội dung nêu mục đích tuyển dụng trực tiếp.'),(1,'Hoạt động thanh niên liên quan nhưng khác sự kiện.'),(0,'Lễ tốt nghiệp 2025 khác sự kiện NCKH 2024.'),(3,'Hồ sơ nêu trực tiếp chức vụ và khoa.'),(0,'Biểu mẫu hồ sơ chung không xác nhận đơn vị của người được hỏi.'),(0,'Thời khóa biểu không xác định doanh nghiệp tuyển dụng.'),(3,'Tiêu đề xác định SmartOSC và tuyển Fresher 2021.'),(2,'Hồ sơ xác định đơn vị công tác, còn thiếu vai trò tại sự kiện.'),(0,'Tài liệu giải thưởng chung không xác nhận người hoặc seminar được hỏi.'),(0,'Bài IT Festival đăng năm 2025, ngoài năm yêu cầu.'),(2,'Bài tuyển dụng đúng năm cung cấp một trong ba ví dụ.'),(1,'Cùng chương trình thực tập MISA nhưng bài không nêu mục đích khóa Web Dev cụ thể.'),(3,'Bài nêu trực tiếp địa điểm tập trung.'),(0,'Phiếu khảo sát không xác nhận mục đích ban hành quy tắc ứng xử.')]
    assert len(blind) == len(primary) and len(extra) == len(secondary)
    manual = {}
    for item, decision in zip(blind+extra, primary+secondary):
        key = item['query_id'], item['candidate_id']
        assert key not in manual
        manual[key] = decision
    # Sửa reference bị cắt tại dấu chấm viết tắt, đối chiếu nguyên văn source.
    q = byid['ltr-0964']
    before = q['reference']
    corrected = 'Địa chỉ: Số 5A Thi Sách, P. Phạm Đình Hổ, Q. Hai Bà Trưng, TP. Hà Nội'
    assert corrected in snapshots['text'][q['evidence'][0]['point_id']]['content']
    q['reference'] = corrected
    write_jsonl(QUALITY / 'reference_review.jsonl', [{'query_id':q['query_id'],'original_reference':before,'reviewed_reference':corrected,'point_id':q['evidence'][0]['point_id'],'reviewer_type':'ai_source_review','reason':'Dấu chấm viết tắt P. làm reference cũ bị cắt.'}])
    review_log = []
    queue = []
    counts = {}
    source_splits = {}
    found_manual = set()
    staged = []
    for kind in KINDS:
        path = ROOT / 'training' / f'{kind}_ranking.parquet'
        table = pq.read_table(path)
        features = json.loads(table.schema.metadata[b'feature_names'])
        rows = table.to_pylist()
        grouped = collections.defaultdict(list)
        stats = collections.Counter()
        for row in rows:
            key = row['query_id'], row['candidate_id']
            q = byid[key[0]]
            payload = snapshots['text' if kind == 'text' else 'image'][key[1]]
            row['original_label'] = row['label']
            row['original_label_status'] = row['label_status']
            row['original_label_reason'] = row['label_reason']
            row['review_status'] = 'pending'
            result = metadata_review(q, row, payload)
            reviewer = 'metadata_rule_review'
            if key in manual:
                found_manual.add(key)
                result = manual[key]
                reviewer = 'ai_source_review'
            if result is not None:
                label, reason = result
                # Không thêm positive ngoài nguồn đã dùng để nhóm và chia tập.
                if label >= 2 and row['original_label'] not in (2,3):
                    evidence_urls = urls([u for e in q['evidence'] for u in e.get('article_urls', [e.get('url')])])
                    if not urls(row['article_urls']) <= evidence_urls:
                        result = None
                if result is not None:
                    row.update(label=label, label_status=reviewer, label_reason=reason, review_status='reviewed')
                    stats['reviewed'] += 1
                    stats[reviewer] += 1
                    stats['changed'] += int(row['original_label'] != label)
                    review_log.append({'ranker':kind,'query_id':key[0],'candidate_id':key[1],'original_label':row['original_label'],'reviewed_label':label,'reviewer_type':reviewer,'reason':reason,'confidence':'high' if reviewer == 'metadata_rule_review' else 'source_based'})
            grouped[key[0]].append(row)
        split_stats = {s:{'queries':0,'pairs':0} for s in ('train','valid','test')}
        for qid, group in grouped.items():
            q = byid[qid]
            # Không mở lại nhóm đã cách ly hoặc chưa rankable. Giữ split v1 cố định.
            labels = {r['label'] for r in group if r['label'] is not None}
            rankable = q['ranking_status'] == 'rankable' and len(labels) >= 2 and max(labels) >= 2
            if q['ranking_status'] == 'rankable' and not rankable:
                q.update(ranking_status='review_no_ranking_preference', split=None)
            if rankable:
                assert not source_keys(q) & protected
                for source in source_keys(q):
                    assert source_splits.setdefault(source,q['split']) == q['split']
                split_stats[q['split']]['queries'] += 1
            for row in group:
                row['query_status'] = q['ranking_status']
                row['eligible'] = rankable and row['label'] is not None
                row['split'] = q['split'] if row['eligible'] else None
                if row['eligible']:
                    split_stats[row['split']]['pairs'] += 1
                    assert all(row[f] is None or math.isfinite(row[f]) for f in features)
                if row['review_status'] == 'pending':
                    stats['pending'] += 1
                    stats['pending_silver' if row['label'] is not None else 'pending_unjudged'] += 1
                # Human review queue không hiển thị nhãn hoặc retrieval score để tránh bias.
                if q['ranking_status'] == 'rankable' and row['review_status'] == 'pending':
                    queue.append({'ranker':kind,'query_id':qid,'candidate_id':row['candidate_id'],'split':q['split'],'reviewed_label':None,'reason':None})
        schema = table.schema.append(pa.field('original_label',pa.int32())).append(pa.field('original_label_status',pa.string())).append(pa.field('original_label_reason',pa.string())).append(pa.field('review_status',pa.string()))
        metadata = dict(schema.metadata)
        metadata.update({b'format_version':b'ltr_v1_reviewed',b'label_status':b'mixed_reviewed_silver',b'baseline':b'eval/ltr_training_v1'})
        out = pa.Table.from_pylist(rows,schema=schema.with_metadata(metadata))
        temp = path.with_suffix('.parquet.review_tmp')
        pq.write_table(out,temp,compression='zstd')
        stored = pq.read_table(temp)
        assert stored.equals(out)
        assert len(rows) == table.num_rows
        for field in features+['query_id','candidate_id','group_id','article_urls','media_url']:
            assert stored[field].equals(table[field]), field
        assert stored['original_label'].equals(table['label'])
        staged.append((temp,path))
        counts[kind] = dict(stats, all_pairs=len(rows), splits=split_stats, label_distribution=dict(collections.Counter(str(r['label']) for r in rows)))
        manifest['rankers'][kind]['splits'] = split_stats
    assert found_manual == set(manual)
    assert len(queries) == len(byid) == 1000
    assert counts['video']['splits']['train']['pairs'] == 0
    for temp,path in staged:
        temp.replace(path)
    write_jsonl(QUALITY / 'relevance_review.jsonl',review_log)
    write_jsonl(QUALITY / 'human_review_queue.jsonl',queue)
    dump(ROOT / 'golden_dataset.json',queries)
    summary = {'status':'mixed_reviewed_silver','human_gold_count':0,'reviewed_pairs':len(review_log),'ai_source_review_pairs':len(manual),'metadata_rule_review_pairs':len(review_log)-len(manual),'changed_pairs':sum(v['changed'] for v in counts.values()),'rankers':counts,'human_review_queue_pairs':len(queue),'reference_corrections':1,'limitations':['Metadata review only verifies requested source, publication year/date or frame timestamp, not visual semantics.','No human annotation; unreviewed labels remain silver or unjudged.','NPZ and candidate audit in eval/ltr_training_v1 remain historical v1 baseline.','Excluded groups stay excluded even if review discovers new grades.']}
    dump(QUALITY / 'relevance_review_summary.json',summary)
    manifest.update(label_status='mixed_reviewed_silver',review=summary,media_url_audit={scope:json.loads((QUALITY/f'media_url_{scope}_summary.json').read_text()) for scope in ('golden','all')})
    dump(ROOT/'manifest.json',manifest)
    print(json.dumps(summary,ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()
