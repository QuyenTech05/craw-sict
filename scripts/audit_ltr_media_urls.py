"""Kiểm tra URL media gốc bằng HTTP GET giới hạn; không tải/lưu file media."""
from __future__ import annotations
import argparse
import collections
import concurrent.futures
import datetime
import json
import time
from pathlib import Path
from urllib.parse import urlsplit
import httpx
import pyarrow.parquet as pq


def check(client, item):
    url, kind = item
    out = {'url': url, 'kind': kind}
    for attempt in range(2):
        try:
            with client.stream('GET', url, headers={'Range': 'bytes=0-1023'}) as response:
                status = response.status_code
                mime = response.headers.get('content-type', '').split(';')[0].lower()
                out.update(http_status=status, content_type=mime, final_url=str(response.url))
                if status in (429, 502, 503, 504) and attempt == 0:
                    time.sleep(2)
                    continue
                if status in (404, 410):
                    state = 'missing_http'
                elif status in (401, 403, 429):
                    state = 'restricted'
                elif status not in (200, 206):
                    state = 'http_error'
                elif kind == 'image':
                    state = 'image_http_ok' if mime.startswith('image/') else 'unexpected_content_type'
                elif kind == 'video':
                    state = 'embed_page_http_ok' if mime == 'text/html' else 'video_http_ok' if mime.startswith('video/') else 'unexpected_content_type'
                else:
                    state = 'article_http_ok' if mime == 'text/html' else 'unexpected_content_type'
                out['status'] = state
                return out
        except httpx.HTTPError as exc:
            out.update(status='network_error', error=type(exc).__name__)
            if attempt == 0:
                time.sleep(1)
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root', type=Path, default=Path('dataset'))
    p.add_argument('--scope', choices=('golden','all'), default='golden')
    p.add_argument('--workers', type=int, default=6)
    args = p.parse_args()
    root = args.root
    items = set()
    for q in json.loads((root/'golden_dataset.json').read_text()):
        for e in q['evidence']:
            if e.get('media_url'):
                items.add((e['media_url'], 'video' if e.get('video_key') else 'image'))
                items.update((u, 'article') for u in e['article_urls'])
    if args.scope == 'all':
        for kind in ('image','video'):
            for row in pq.read_table(root/'training'/f'{kind}_ranking.parquet', columns=['media_url','article_urls']).to_pylist():
                items.add((row['media_url'],kind))
                items.update((u,'article') for u in row['article_urls'])
    items = sorted(items)
    allowed = {'sict.haui.edu.vn','www.haui.edu.vn','haui.edu.vn','www.youtube.com','youtube.com','youtu.be'}
    assert all(urlsplit(u).scheme in ('http','https') and urlsplit(u).hostname in allowed for u,_ in items)
    outdir = root/'quality'
    outdir.mkdir(exist_ok=True)
    path = outdir/f'media_url_{args.scope}.jsonl'
    done = {}
    if path.exists():
        done = {(r['url'],r['kind']):r for r in map(json.loads,path.read_text().splitlines())}
    print('URL checks',len(items),'already checked',len(done),flush=True)
    todo = [item for item in items if item not in done]
    with httpx.Client(timeout=8,follow_redirects=True, max_redirects=5, headers={'User-Agent':'Mozilla/5.0 SICT-Dataset-Link-Check/1.0'}, limits=httpx.Limits(max_connections=args.workers)) as client, concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool, path.open('a',encoding='utf-8') as f:
        pending = {pool.submit(check,client,item):item for item in todo}
        for future in concurrent.futures.as_completed(pending):
            result=future.result()
            result['checked_at']=datetime.datetime.now(datetime.timezone.utc).isoformat()
            done[pending[future]]=result
            f.write(json.dumps(result,ensure_ascii=False)+'\n');f.flush()
            if len(done)%100==0: print('Checked',len(done),'/',len(items),flush=True)
    counts = collections.Counter((r['kind'],r['status']) for r in done.values())
    summary={'scope':args.scope,'unique_url_kind_pairs':len(items),'checked':len(done),'counts':{f'{k}/{s}':v for (k,s),v in sorted(counts.items())},'note':'HTTP success for video embed does not verify playback; no media bodies stored.'}
    (outdir/f'media_url_{args.scope}_summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(summary,ensure_ascii=False),flush=True)

if __name__=='__main__': main()
