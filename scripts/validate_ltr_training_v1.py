"""Kiểm tra dataset LambdaMART đã xuất, không gọi dịch vụ retrieval."""
from __future__ import annotations

import argparse
import collections
import gzip
import json
from pathlib import Path

import numpy as np
from export_ltr_training_v1 import SCHEMAS, SPLITS, digest, protected_keys, read_jsonl, source_keys, values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, default=Path('eval/ltr_training_v1'))
    parser.add_argument('--golden', type=Path, default=Path('eval/ltr_golden_v1.jsonl'))
    args = parser.parse_args()
    root = args.dataset
    manifest = json.loads((root / 'manifest.json').read_text())
    assert manifest['complete_collection']
    assert digest(args.golden) == manifest['golden_sha256']
    questions = {q['query_id']: q for q in read_jsonl(args.golden)}
    decisions = {q['query_id']: q for q in read_jsonl(root / 'query_splits.jsonl')}
    assert len(questions) == len(decisions) == 1000 and questions.keys() == decisions.keys()
    assert collections.Counter(q['status'] for q in decisions.values()) == manifest['query_decisions']
    paths = [Path(p) for p in manifest['protected_eval_files']]
    for path in paths:
        assert digest(path) == manifest['protected_eval_files'][str(path)]
    protected = protected_keys(paths)
    audit = {}
    with gzip.open(root / 'candidate_audit.jsonl.gz', 'rt', encoding='utf-8') as f:
        for line in f:
            row = json.loads(line)
            key = (row['query_id'], row['candidate_id'])
            assert key not in audit
            assert row['query_id'] in questions
            assert row['label'] is None or row['label'] in range(4)
            assert row['label_status'] == ('unjudged' if row['label'] is None else 'silver_rule')
            audit[key] = row
    assert {q for q, _ in audit} == {q for q, row in questions.items() if row['answerable'] is True and row['evidence']}
    assert dict(collections.Counter(str(r['label']) for r in audit.values())) == manifest['candidate_labels_all']
    seen_queries, seen_groups, seen_sources, positive_docs = {}, {}, {}, {}
    used = set()
    for ranker, schema in SCHEMAS.items():
        for split in SPLITS:
            with np.load(root / ranker / f'{split}.npz', allow_pickle=False) as data:
                X, y, group = data['X'], data['y'], data['group']
                qids, cids = data['query_id'], data['candidate_id']
                assert list(data['feature_names']) == schema
                assert X.dtype == np.float32 and y.dtype == group.dtype == np.int32
                assert X.shape == (len(y), len(schema))
                assert len(y) == len(qids) == len(cids) == group.sum()
                assert np.isfinite(X[~np.isnan(X)]).all()
                stat = manifest['rankers'][ranker][split]
                assert (len(group), len(y)) == (stat['queries'], stat['pairs'])
                assert dict(collections.Counter(str(v) for v in y.tolist())) == stat['labels']
                offset = 0
                for size in group:
                    end = offset + int(size)
                    qid = str(qids[offset])
                    assert size >= 2 and len(set(qids[offset:end])) == 1
                    assert y[offset:end].max() >= 2 and y[offset:end].min() < y[offset:end].max()
                    assert qid not in seen_queries
                    seen_queries[qid] = split
                    decision = decisions[qid]
                    assert decision['status'] == 'rankable' and decision['split'] == split
                    assert seen_groups.setdefault(decision['group_id'], split) == split
                    keys = source_keys(questions[qid])
                    assert not keys & protected
                    for key in keys:
                        assert seen_sources.setdefault(key, split) == split
                    for i in range(offset, end):
                        key = (qid, str(cids[i]))
                        assert key not in used
                        used.add(key)
                        row = audit[key]
                        assert row['ranker'] == ranker and row['label'] == y[i]
                        expected = np.array([np.nan if row['features'][f] is None else row['features'][f] for f in schema], dtype=np.float32)
                        assert np.array_equal(X[i], expected, equal_nan=True)
                        if y[i] >= 2:
                            for doc in values(row.get('document_id')):
                                assert positive_docs.setdefault(str(doc), split) == split
                    offset = end
                print(f'PASS {ranker}/{split}: {len(group)} query, {len(y)} pair, {len(schema)} feature')
    assert set(seen_queries) == {q for q, row in decisions.items() if row['status'] == 'rankable'}
    assert used == {k for k, row in audit.items() if k[0] in seen_queries and row['label'] is not None}
    print(f'PASS {len(audit)} candidate pairs, {len(used)} training-ready pairs, {len(seen_queries)} queries')
    print('PASS tính toàn vẹn, group size, schema, nhãn, source/positive-document overlap và protected eval.')
    print('Nhãn silver tự động: kiểm tra cấu trúc không thay thế duyệt relevance ngữ nghĩa.')


if __name__ == '__main__':
    main()
