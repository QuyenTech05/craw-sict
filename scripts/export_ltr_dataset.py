"""Đóng gói LTR v1 thành JSON và Parquet, chỉ lưu tham chiếu media gốc."""
from __future__ import annotations

import argparse
import collections
import gzip
import json
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pyarrow.compute as pc


def read_jsonl(path):
    with path.open(encoding='utf-8') as f:
        return [json.loads(line) for line in f if line.strip()]


def original_media(payload):
    url = payload['url']
    pages = payload['page_urls']
    assert urlsplit(url).scheme in ('http', 'https')
    assert any(urlsplit(page).hostname == 'sict.haui.edu.vn' for page in pages)
    return {
        'media_url': url,
        'article_urls': pages,
        'media_key': payload['media_key'],
        'video_key': payload.get('video_key'),
        'timestamp': payload.get('timestamp'),
    }


def ranking_schema(features):
    return pa.schema([
        ('query_id', pa.string()), ('group_id', pa.string()),
        ('category', pa.string()), ('candidate_id', pa.string()),
        ('chunk_id', pa.string()), ('document_ids', pa.list_(pa.int64())),
        ('article_urls', pa.list_(pa.string())), ('media_url', pa.string()),
        ('media_key', pa.string()), ('video_key', pa.string()),
        ('timestamp', pa.float64()), ('label', pa.int32()),
        ('label_status', pa.string()), ('label_reason', pa.string()),
        ('query_status', pa.string()), ('split', pa.string()),
        ('eligible', pa.bool_()),
        *[(feature, pa.float32()) for feature in features],
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot-dir', type=Path, default=Path('/tmp'))
    parser.add_argument('--source', type=Path, default=Path('eval/ltr_training_v1'))
    parser.add_argument('--golden', type=Path, default=Path('eval/ltr_golden_v1.jsonl'))
    parser.add_argument('--out', type=Path, default=Path('dataset'))
    args = parser.parse_args()
    manifest = json.loads((args.source / 'manifest.json').read_text())
    assert manifest['complete_collection']
    queries = read_jsonl(args.golden)
    decisions = {r['query_id']: r for r in read_jsonl(args.source / 'query_splits.jsonl')}
    assert len(queries) == len(decisions) == 1000
    snapshots = {k: {r['id']: r['payload'] for r in read_jsonl(args.snapshot_dir / f'ltr_{k}_points.jsonl')} for k in ('text', 'image')}
    for query in queries:
        decision = decisions[query['query_id']]
        query['ranking_status'] = decision['status']
        query['split'] = decision['split']
        query['group_id'] = decision['group_id']
        for evidence in query['evidence']:
            if evidence['collection'] == 'sict_image_v3':
                payload = snapshots['image'][evidence['point_id']]
                media = original_media(payload)
                assert evidence['url'] == media['media_url']
                evidence.update(media)
    rows = collections.defaultdict(list)
    with gzip.open(args.source / 'candidate_audit.jsonl.gz', 'rt', encoding='utf-8') as f:
        for line in f:
            pair = json.loads(line)
            kind = pair['ranker']
            decision = decisions[pair['query_id']]
            payload = snapshots['text' if kind == 'text' else 'image'][pair['candidate_id']]
            eligible = decision['status'] == 'rankable' and pair['label'] is not None
            docs = pair['document_id']
            row = {k: pair[k] for k in ('query_id', 'category', 'candidate_id', 'chunk_id', 'label', 'label_status', 'label_reason')}
            row.update(group_id=decision['group_id'], document_ids=docs if isinstance(docs, list) else [docs],
                       query_status=decision['status'], split=decision['split'] if eligible else None, eligible=eligible)
            if kind == 'text':
                row.update(article_urls=[payload['url']], media_url=None, media_key=None, video_key=None, timestamp=None)
            else:
                row.update(original_media(payload))
            row.update(pair['features'])
            rows[kind].append(row)
    args.out.mkdir(parents=True, exist_ok=False)
    training = args.out / 'training'
    training.mkdir()
    (args.out / 'models').mkdir()
    (args.out / 'golden_dataset.json').write_text(json.dumps(queries, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    summary = {}
    for kind, features in manifest['feature_names'].items():
        candidates = rows[kind]
        candidates.sort(key=lambda r: (r['split'] or 'excluded', r['query_id'], r['candidate_id']))
        table = pa.Table.from_pylist(candidates, schema=ranking_schema(features))
        metadata = {b'feature_names': json.dumps(features).encode(), b'label_status': b'silver_rule',
                    b'training_filter': b'eligible = true AND split = train', b'format_version': b'ltr_v1'}
        path = training / f'{kind}_ranking.parquet'
        pq.write_table(table.replace_schema_metadata(metadata), path, compression='zstd')
        stored = pq.read_table(path)
        assert stored.num_rows == len(candidates)
        assert stored.equals(table, check_metadata=False)
        summary[kind] = {'all_pairs': stored.num_rows, 'feature_names': features, 'splits': {}}
        for split in ('train', 'valid', 'test'):
            # Kiểm tra từng pair/feature so với NPZ đã kiểm định trước đó.
            selected = { (r['query_id'], r['candidate_id']): r for r in stored.filter(pc.equal(stored['split'], split)).to_pylist() }
            with np.load(args.source / kind / f'{split}.npz', allow_pickle=False) as original:
                keys = list(zip(original['query_id'].tolist(), original['candidate_id'].tolist()))
                assert len(selected) == len(keys) and set(selected) == set(keys)
                labels = np.array([selected[key]['label'] for key in keys], dtype=np.int32)
                matrix = np.array([[np.nan if selected[key][f] is None else selected[key][f] for f in features] for key in keys], dtype=np.float32).reshape(-1,len(features))
                assert np.array_equal(labels, original['y'])
                assert np.array_equal(matrix, original['X'], equal_nan=True)
                assert all(selected[key]['eligible'] for key in keys)
                summary[kind]['splits'][split] = {'queries': len(original['group']), 'pairs': len(keys)}
        print(kind, summary[kind])
    assert sum(v['all_pairs'] for v in summary.values()) == sum(manifest['candidate_labels_all'].values())
    assert len(json.loads((args.out / 'golden_dataset.json').read_text())) == 1000
    (args.out / 'manifest.json').write_text(json.dumps({'label_status': 'silver_rule', 'golden_queries': len(queries), 'rankers': summary, 'source_manifest': manifest}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print('PASS: JSON/Parquet, original media references, all candidate counts and NPZ parity.')


if __name__ == '__main__':
    main()
