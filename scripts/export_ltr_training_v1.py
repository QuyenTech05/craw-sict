"""Xuất dữ liệu LambdaMART từ candidate retrieval đã thu trên local v3."""
from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import json
import math
import random
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

import numpy as np
from collect_ltr_training_v1 import FEATURES, MEDIA_FEATURES, FRAME_FEATURES, norm, read_jsonl

SCHEMAS = {"text": FEATURES, "image": MEDIA_FEATURES, "video": FRAME_FEATURES}
SPLITS = ("train", "valid", "test")
RATIOS = (0.7, 0.15, 0.15)


def values(value):
    return value if isinstance(value, list) else [value] if value is not None else []


def canonical_url(value):
    p = urlsplit(value.rstrip('.,;)]'))
    return p.netloc.lower() + unquote(p.path).rstrip('/')


def source_keys(query):
    keys = {("question", norm(query['question']))}
    for evidence in query['evidence']:
        for field in ('point_id', 'document_id', 'media_key', 'video_key'):
            keys.update((field, str(v)) for v in values(evidence.get(field)) if v)
        for url in values(evidence.get('url')) + values(evidence.get('page_urls')):
            if url:
                keys.add(('url', canonical_url(url)))
    return keys


def protected_keys(paths):
    keys = set()
    for path in paths:
        for row in read_jsonl(path):
            if row.get('question'):
                keys.add(('question', norm(row['question'])))
            # Các URL nguồn có thể nằm trong field source, reference hoặc expected_*.
            for url in re.findall(r'https?://[^\s"<>\\]+', json.dumps(row, ensure_ascii=False)):
                keys.add(('url', canonical_url(url)))
            for field, key in [('expected_media_keys', 'media_key'), ('expected_video_keys', 'video_key')]:
                keys.update((key, str(v)) for v in values(row.get(field)) if isinstance(v, str))
    return keys


def connected_groups(queries):
    parent = {q['group_id']: q['group_id'] for q in queries}
    owners = {}
    def find(g):
        while parent[g] != g:
            parent[g] = parent[parent[g]]
            g = parent[g]
        return g
    for q in queries:
        g = q['group_id']
        for key in source_keys(q):
            previous = owners.setdefault(key, g)
            a, b = sorted((find(g), find(previous)))
            parent[b] = a
    return {q['query_id']: find(q['group_id']) for q in queries}


def choose_splits(groups, rankable):
    """Phân bổ theo connected group, cân bằng số query mỗi ranker."""
    counts = collections.defaultdict(collections.Counter)
    for qid, pairs in rankable.items():
        counts[groups[qid]][pairs[0]['ranker']] += 1
    totals = collections.Counter()
    for count in counts.values():
        totals.update(count)
    current = {s: collections.Counter() for s in SPLITS}
    rng = random.Random(20261130)
    ordered = sorted(counts)
    rng.shuffle(ordered)
    ordered.sort(key=lambda g: sum(counts[g].values()), reverse=True)
    assignment = {}
    for g in ordered:
        def cost(s):
            ratio = RATIOS[SPLITS.index(s)]
            return sum(((current[s][k] + n - totals[k] * ratio)**2 - (current[s][k] - totals[k] * ratio)**2) / max(1, totals[k]) for k, n in counts[g].items())
        split = min(SPLITS, key=cost)
        assignment[g] = split
        current[split].update(counts[g])
    return assignment


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def export_split(path, groups, schema):
    rows = [row for pairs in groups for row in pairs]
    X = np.array([[np.nan if row['features'][f] is None else row['features'][f] for f in schema] for row in rows], dtype=np.float32).reshape(-1, len(schema))
    y = np.array([row['label'] for row in rows], dtype=np.int32)
    group = np.array([len(pairs) for pairs in groups], dtype=np.int32)
    np.savez_compressed(path, X=X, y=y, group=group,
                        feature_names=np.array(schema),
                        query_id=np.array([r['query_id'] for r in rows], dtype=str),
                        candidate_id=np.array([r['candidate_id'] for r in rows], dtype=str))
    with np.load(path, allow_pickle=False) as data:
        assert data['X'].shape == (len(y), len(schema))
        assert len(data['y']) == int(data['group'].sum())
        assert np.isfinite(data['X'][~np.isnan(data['X'])]).all()
        offset = 0
        for size in data['group']:
            labels = data['y'][offset:offset+size]
            assert size >= 2 and labels.max() >= 2 and labels.min() < labels.max()
            assert len(set(data['query_id'][offset:offset+size])) == 1
            offset += size
    return {'queries': len(groups), 'pairs': len(rows), 'labels': dict(sorted(collections.Counter(y.tolist()).items())), 'missing_features': {f: int(np.isnan(X[:, i]).sum()) for i, f in enumerate(schema)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--golden', type=Path, default=Path('eval/ltr_golden_v1.jsonl'))
    parser.add_argument('--checkpoint', type=Path, required=True)
    parser.add_argument('--out', type=Path, default=Path('eval/ltr_training_v1'))
    parser.add_argument('--allow-partial', action='store_true')
    args = parser.parse_args()
    queries = read_jsonl(args.golden)
    byid = {q['query_id']: q for q in queries}
    assert len(byid) == len(queries) == 1000
    eligible = {q['query_id'] for q in queries if q['answerable'] is True and q['evidence']}
    checkpoint = read_jsonl(args.checkpoint)
    collected = {q['query_id']: q['pairs'] for q in checkpoint}
    assert len(collected) == len(checkpoint) and set(collected) <= eligible
    if set(collected) != eligible and not args.allow_partial:
        raise ValueError(f'Checkpoint chưa đủ: {len(collected)}/{len(eligible)}')
    paths = sorted(p for p in args.golden.parent.glob('*.jsonl') if not p.name.startswith('ltr_'))
    protected = protected_keys(paths)
    groups = connected_groups(queries)
    quarantined = {groups[q['query_id']] for q in queries if source_keys(q) & protected}
    rankable = {}
    decisions = {}
    labels = collections.Counter()
    for q in queries:
        qid = q['query_id']
        pairs = collected.get(qid, [])
        seen = set()
        ranker = q['category'] if q['category'] in ('image', 'video') else 'text'
        for row in pairs:
            assert row['query_id'] == qid and row['group_id'] == q['group_id'] and row['ranker'] == ranker
            assert row['candidate_id'] not in seen
            seen.add(row['candidate_id'])
            assert set(row['features']) == set(SCHEMAS[ranker])
            assert row['label'] is None or type(row['label']) is int and 0 <= row['label'] <= 3
            assert all(v is None or isinstance(v, (int, float)) and math.isfinite(v) for v in row['features'].values())
            labels[str(row['label'])] += 1
        judged = [row for row in pairs if row['label'] is not None]
        grades = {row['label'] for row in judged}
        if qid not in eligible:
            reason = 'audio_unavailable' if q['category'] == 'audio' else 'no_verified_answer'
        elif qid not in collected:
            reason = 'not_collected'
        elif groups[qid] in quarantined:
            reason = 'protected_eval_overlap'
        elif not grades or max(grades) < 2:
            reason = 'no_retrieved_positive'
        elif len(grades) < 2:
            reason = 'no_ranking_preference'
        else:
            reason = 'rankable'
            rankable[qid] = judged
        decisions[qid] = reason
    assignment = choose_splits(groups, rankable)
    partition = collections.defaultdict(list)
    for qid, pairs in sorted(rankable.items()):
        partition[pairs[0]['ranker'], assignment[groups[qid]]].append(pairs)
    # Kiểm tra không rò rỉ source, query, alias giữa các tập và protected eval.
    seen_sources = {}
    for qid in rankable:
        split = assignment[groups[qid]]
        assert not source_keys(byid[qid]) & protected
        for key in source_keys(byid[qid]):
            assert seen_sources.setdefault(key, split) == split
    args.out.mkdir(parents=True, exist_ok=True)
    stats = {}
    for ranker, schema in SCHEMAS.items():
        folder = args.out / ranker
        folder.mkdir(exist_ok=True)
        stats[ranker] = {split: export_split(folder / f'{split}.npz', partition[ranker, split], schema) for split in SPLITS}
    with gzip.open(args.out / 'candidate_audit.jsonl.gz', 'wt', encoding='utf-8') as out:
        for qid, pairs in sorted(collected.items()):
            for row in pairs:
                out.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n')
    with (args.out / 'query_splits.jsonl').open('w', encoding='utf-8') as out:
        for q in queries:
            qid = q['query_id']
            reason = decisions[qid]
            out.write(json.dumps({'query_id': qid, 'category': q['category'], 'group_id': groups[qid], 'status': reason, 'split': assignment[groups[qid]] if qid in rankable else None}, ensure_ascii=False) + '\n')
    manifest = {
        'version': 'ltr_training_v1', 'label_status': 'silver_rule',
        'complete_collection': set(collected) == eligible,
        'golden_queries': len(queries), 'eligible_queries': len(eligible), 'collected_queries': len(collected),
        'rankable_queries': len(rankable), 'candidate_labels_all': dict(labels),
        'query_decisions': dict(collections.Counter(decisions.values())),
        'protected_eval_files': {str(p): digest(p) for p in paths},
        'golden_sha256': digest(args.golden), 'checkpoint_sha256': digest(args.checkpoint),
        'collector_sha256': digest(Path(__file__).with_name('collect_ltr_training_v1.py')),
        'exporter_sha256': digest(Path(__file__)),
        'connected_groups': len(set(groups.values())), 'quarantined_groups': len(quarantined),
        'split_target': dict(zip(SPLITS, RATIOS)), 'split_seed': 20261130,
        'feature_names': SCHEMAS, 'rankers': stats,
        'limitations': ['rule-based relevance; requires human review for gold', 'offline retrieval feature semantics; verify production parity before serving', 'text-to-media only; no audio index', 'video caption ranks expanded to frames; timestamp feature reflects explicit query timestamp'],
    }
    (args.out / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({k: v for k, v in manifest.items() if k in ('golden_queries', 'eligible_queries', 'collected_queries', 'rankable_queries', 'candidate_labels_all', 'query_decisions', 'connected_groups', 'quarantined_groups')}, indent=2))
    for ranker, splits in stats.items():
        print(ranker, {s: (v['queries'], v['pairs'], v['labels']) for s, v in splits.items()})


if __name__ == '__main__':
    main()
