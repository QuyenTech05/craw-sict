"""Rà soát nguồn, reference và split của dataset LTR đã review, chạy offline."""
from collections import Counter, defaultdict
from pathlib import Path
import gzip
import json
import math
import tempfile

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from export_ltr_training_v1 import canonical_url, digest, protected_keys, source_keys

ROOT = Path('dataset')
QUALITY = ROOT / 'quality'
KINDS = ('text', 'image', 'video')
SPLITS = ('train', 'valid', 'test')
FIXES = {
    'ltr-0032': '✔️ Địa điểm: Tầng 5, Tháp C, Tòa nhà Central Point, 219 Trung Kính, P. Yên Hòa, Q. Cầu Giấy, Hà Nội',
    'ltr-0035': 'Địa chỉ: Số 5A Thi Sách, P. Phạm Đình Hổ, Q. Hai Bà Trưng, TP. Hà Nội',
    'ltr-0064': 'Nhằm giúp các bạn sinh viên yêu thích lập trình, đặc biệt là lập trình website và ứng dụng bằng ngôn ngữ PHP nắm bắt được các xu hướng hiện nay tại các doanh nghiệp thực tế',
    'ltr-0283': 'Nâng cao năng lực chuyên môn Định hướng nghề nghiệp rõ ràng Sẵn sàng đáp ứng nhu cầu tuyển dụng của doanh nghiệp',
    'ltr-0342': 'Thực hiện kế hoạch đào tạo Sau đại học, ngày 24/5/2024, Khoa Công nghệ thông tin - Trường Đại học Công Nghiệp Hà Nội tổ chức buổi bảo vệ luận văn thạc sĩ cho học viên cao học Hệ thống thông tin, Khóa 11 và Khóa 12.',
    'ltr-0988': 'Thời gian tập trung: 14h30, Thứ Sáu, ngày 10/7/2026. Địa điểm: Hội trường tầng 3, nhà A11. Thời gian ghi hình: Thứ Ba, ngày 14/7/2026. Địa điểm: Trường quay S1 – Đài Truyền hình Việt Nam.',
}

def load(path):
    return json.loads(path.read_text())

def read_jsonl(path):
    with path.open() as f:
        return [json.loads(line) for line in f if line.strip()]

def dump(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + '\n')

def jsonl(path, rows):
    with path.open('w') as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n')

def keys(row):
    result = {('point_id', row['candidate_id'])}
    result.update(('url', canonical_url(u)) for u in row['article_urls'] if u)
    result.update(('document_id', str(d)) for d in row['document_ids'] if d is not None)
    result.update((f, row[f]) for f in ('media_key', 'video_key') if row[f])
    if row['media_url']:
        result.add(('url', canonical_url(row['media_url'])))
    return result

def main():
    manifest = load(ROOT/'manifest.json')
    assert manifest['label_status'] == 'mixed_reviewed_silver'
    assert 'quality_finalization' not in manifest, 'Đã chạy finalization.'
    queries = load(ROOT/'golden_dataset.json')
    byid = {q['query_id']: q for q in queries}
    protected_files = manifest['source_manifest']['protected_eval_files']
    assert all(digest(Path(p)) == sha for p, sha in protected_files.items())
    protected = protected_keys([Path(p) for p in protected_files])
    baseline = {q['query_id']: q for q in read_jsonl(Path('eval/ltr_golden_v1.jsonl'))}
    assert len(queries) == len(byid) == len(baseline) == 1000
    assert all(q['question'] == baseline[qid]['question'] and q['category'] == baseline[qid]['category'] for qid,q in byid.items())
    tables = {k: pq.read_table(ROOT/'training'/f'{k}_ranking.parquet') for k in KINDS}
    rows = {k: t.to_pylist() for k,t in tables.items()}
    snapshots = {r['id']: r['payload'] for r in read_jsonl(Path('/tmp/ltr_text_points.jsonl'))}
    refs = read_jsonl(QUALITY/'reference_review.jsonl')
    for qid, answer in FIXES.items():
        q = byid[qid]
        point = q['evidence'][0]['point_id']
        assert answer in snapshots[point]['content'], qid
        assert any(r['query_id']==qid and r['candidate_id']==point and r['label']==3 for r in rows['text']), qid
        refs.append(dict(query_id=qid, original_reference=q['reference'], reviewed_reference=answer,
                         point_id=point, reviewer_type='ai_source_review', reason='Đối chiếu nội dung nguồn, sửa reference thiếu hoặc lệch ý.'))
        q['reference'] = answer
    q = byid['ltr-0128']
    assert q['ranking_status'] == 'protected_eval_overlap'
    refs.append(dict(query_id=q['query_id'], original_reference=q['reference'], reviewed_reference=None,
                     point_id=q['evidence'][0]['point_id'], reviewer_type='ai_source_review', reason='Reference trả lời chính sách ưu tiên thay vì mục đích tuyển sinh; đã cách ly nguồn eval.'))
    q.update(reference=None, answerable=False, reference_review_status='invalid_reference')
    group = byid['ltr-0769']['group_id']
    quarantined = {q['query_id'] for q in queries if q['group_id']==group and q['ranking_status']=='rankable'}
    for qid in quarantined:
        byid[qid].update(ranking_status='protected_candidate_group_overlap', split=None)

    owners = {}
    for q in queries:
        if q['ranking_status']=='rankable':
            for key in source_keys(q):
                assert key not in protected
                assert owners.setdefault(key,q['split'])==q['split']
    sizes = Counter(q['split'] for q in queries if q['ranking_status']=='rankable')
    votes, strong = defaultdict(Counter), defaultdict(Counter)
    for candidates in rows.values():
        for r in candidates:
            if not r['eligible'] or r['query_id'] in quarantined or r['label']<=0:
                continue
            source = keys(r)
            if source & protected:
                continue
            for key in source:
                votes[key][r['split']]+=1
                if r['label']>=2:
                    strong[key][r['split']]+=r['label']
    for key, counts in votes.items():
        owners.setdefault(key, max(counts, key=lambda s:(strong[key][s], counts[s]/sizes[s], s)))

    excluded = Counter()
    for candidates in rows.values():
        groups = defaultdict(list)
        for r in candidates:
            q = byid[r['query_id']]
            source = keys(r)
            reason = None
            if q['ranking_status']!='rankable':
                reason = q['ranking_status']
            elif source & protected:
                reason = 'protected_candidate_source'
            elif any(owners.get(key,q['split'])!=q['split'] for key in source):
                reason = 'cross_split_positive_source'
            elif r['label'] is None:
                reason = 'unjudged'
            r['quality_exclusion_reason'] = reason
            if r['eligible'] and reason:
                excluded[reason]+=1
            r['eligible'] = reason is None
            groups[r['query_id']].append(r)
        for qid, candidates in groups.items():
            q = byid[qid]
            grades = {r['label'] for r in candidates if r['eligible']}
            if q['ranking_status']=='rankable' and (len(grades)<2 or max(grades)<2):
                q.update(ranking_status='quality_no_ranking_preference', split=None)
                for r in candidates:
                    if r['eligible']:
                        excluded['quality_no_ranking_preference']+=1
                    r.update(eligible=False, quality_exclusion_reason='quality_no_ranking_preference')
            for r in candidates:
                r.update(query_status=q['ranking_status'],split=q['split'] if r['eligible'] else None)

    audit = {}
    with gzip.open('eval/ltr_training_v1/candidate_audit.jsonl.gz','rt') as f:
        for line in f:
            r = json.loads(line)
            audit[r['ranker'],r['query_id'],r['candidate_id']] = r
    assert len(audit)==57407
    stats, queue, seen, positive_splits = {}, [], set(), {}
    for kind, candidates in rows.items():
        splits = {s:{'queries':0,'pairs':0} for s in SPLITS}
        features = manifest['rankers'][kind]['feature_names']
        for r in candidates:
            key = kind,r['query_id'],r['candidate_id']
            assert key not in seen
            seen.add(key)
            original = audit[key]
            assert r['original_label']==original['label']
            assert r['original_label_status']==original['label_status']
            for f in features:
                value = original['features'][f]
                assert r[f] == (None if value is None else float(np.float32(value))), (key,f)
                assert r[f] is None or math.isfinite(r[f])
            if r['eligible']:
                assert r['label'] in (0,1,2,3) and r['split'] in SPLITS
                assert not keys(r)&protected
                if r['label']>0:
                    for source in keys(r):
                        assert positive_splits.setdefault(source,r['split'])==r['split']
            if r['review_status']=='pending' and byid[r['query_id']]['ranking_status']=='rankable' and r['quality_exclusion_reason'] in (None,'unjudged'):
                queue.append(dict(ranker=kind,query_id=r['query_id'],candidate_id=r['candidate_id'],split=byid[r['query_id']]['split'],reviewed_label=None,reason=None))
        for s in SPLITS:
            selected = [r for r in candidates if r['split']==s]
            groups = defaultdict(set)
            for r in selected:
                groups[r['query_id']].add(r['label'])
            assert all(len(v)>=2 and max(v)>=2 for v in groups.values())
            splits[s] = dict(queries=len(groups),pairs=len(selected))
        stats[kind] = splits
        manifest['rankers'][kind]['splits'] = splits
    assert seen == set(audit)
    for candidates in rows.values():
        for r in candidates:
            if r['eligible']:
                assert all(positive_splits.get(k,r['split'])==r['split'] for k in keys(r))
    assert all(v['pairs']==0 for v in stats['video'].values())
    videos = {}
    for r in read_jsonl(Path('/tmp/ltr_image_points.jsonl')):
        p = r['payload']
        if not p.get('video_key'):
            continue
        v = videos.setdefault(p['video_key'],dict(video_key=p['video_key'],frame_count=0,article_urls=set(),media_urls=set()))
        v['frame_count']+=1
        v['article_urls'].update(p['page_urls'])
        v['media_urls'].add(p['url'])
    for v in videos.values():
        v['article_urls']=sorted(v['article_urls'])
        v['media_urls']=sorted(v['media_urls'])
        v['protected_article_urls']=[u for u in v['article_urls'] if ('url',canonical_url(u)) in protected]
        assert v['protected_article_urls']
    assert len(videos)==17 and sum(v['frame_count'] for v in videos.values())==175
    result = dict(status='passed',golden_queries=len(queries),categories=dict(Counter(q['category'] for q in queries)),
                  all_pairs=len(seen),splits=stats,query_statuses=dict(Counter(q['ranking_status'] for q in queries)),
                  excluded_previously_eligible_pairs=dict(excluded),quarantined_group_queries=sorted(quarantined),
                  reference_corrections=len([r for r in refs if r['reviewed_reference'] is not None]),
                  invalid_references=1,human_gold_count=0,human_review_queue_pairs=len(queue),
                  checks=['original features and labels match candidate audit','protected evaluation hashes unchanged','eligible candidate sources disjoint from protected eval','positive candidate source keys disjoint across splits','no eligible candidate references a positive source of another split','every eligible group has distinct grades and at least one grade >=2'],
                  policy='Evidence split first, then strongest relevance and split-normalized positive candidate frequency; conflicting pairs retained for audit but excluded from ranking. Shared grade-zero-only sources can remain.',
                  limitations=['Silver and AI/metadata review; no human Gold','Video playback and visual semantics not verified','No independent indexed videos or audio','Offline-serving feature parity unverified'])
    review = manifest['review']
    review['reference_corrections']=result['reference_corrections']
    review['human_review_queue_pairs']=len(queue)
    for k in KINDS:
        review['rankers'][k]['splits']=stats[k]
    manifest['quality_finalization']=result
    manifest['video_oembed_audit']=load(QUALITY/'video_oembed_audit.json')
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        staging=Path(tmp)
        files=[]
        for k, t in tables.items():
            schema=t.schema.append(pa.field('quality_exclusion_reason',pa.string()))
            out=pa.Table.from_pylist(rows[k],schema=schema)
            name=f'{k}_ranking.parquet'
            pq.write_table(out,staging/name,compression='zstd')
            restored=pq.read_table(staging/name)
            assert restored.equals(out)
            for f in t.column_names:
                if f not in ('eligible','split','query_status'):
                    assert restored[f].equals(t[f]), f
            files.append((name,ROOT/'training'/name))
        for name,obj,dest in [
            ('golden_dataset.json',queries,ROOT/'golden_dataset.json'),
            ('manifest.json',manifest,ROOT/'manifest.json'),
            ('final_validation.json',result,QUALITY/'final_validation.json'),
            ('relevance_review_summary.json',review,QUALITY/'relevance_review_summary.json'),
            ('video_source_inventory.json',dict(videos=list(videos.values()),independent_indexed_videos=0,frame_count=175),QUALITY/'video_source_inventory.json'),
        ]:
            dump(staging/name,obj)
            files.append((name,dest))
        for name,items in [('reference_review.jsonl',refs),('human_review_queue.jsonl',queue)]:
            jsonl(staging/name,items)
            files.append((name,QUALITY/name))
        assert all(digest(Path(p))==sha for p,sha in protected_files.items())
        for name,dest in files:
            (staging/name).replace(dest)
    print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__=='__main__':
    main()
