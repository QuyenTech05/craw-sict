"""Thu query-candidate pairs từ Qdrant v3 local, không gọi API chat/LLM/VM."""
from __future__ import annotations
import argparse
import collections
import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import httpx
from qdrant_client import QdrantClient, models
from sict_crawler.core.sparse import query_vector, question_terms
from sict_crawler.core.text import fold

TEXT = "sict_text_v3"
IMAGE = "sict_image_v3"
OCR = "sict_ocr_v3"
PREFIX = "Represent the query for retrieving evidence documents: "
FEATURES = [
    "dense_score", "dense_rank", "bm25_score", "bm25_rank", "rrf_score",
    "rrf_rank", "retrieval_agreement", "keyword_coverage", "title_coverage",
    "exact_phrase", "keyword_proximity", "year_match", "query_has_date",
    "concept_match_count", "query_has_concept", "graph_score", "graph_rank",
]
MEDIA_FEATURES = [
    "dense_score", "dense_rank", "caption_bm25_score", "caption_bm25_rank",
    "rrf_score", "rrf_rank", "retrieval_agreement", "keyword_coverage",
    "title_coverage", "exact_phrase", "year_match", "query_has_date",
]
FRAME_FEATURES = MEDIA_FEATURES + ["timestamp_distance"]
STOP = set("sict haui truong khoa cong nghe thong tin truyen thong dai hoc cong nghiep ha noi bai viet noi dung hoat dong thong bao theo nam thoi gian dien ra duoc nao gi mot cho tim xem hinh anh video khung giay moc don vi cong tac ho so can bo".split())
PROTECTED = ("multimodal_v1.jsonl", "golden_v2.jsonl", "list_v2.jsonl", "person_v1.jsonl", "media_v1.jsonl")
def read_jsonl(path):
    with Path(path).open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]

def write_line(f, obj):
    f.write(json.dumps(obj, ensure_ascii=False, allow_nan=False) + "\n")

def norm(s):
    return " ".join(re.findall(r"[a-z0-9]+", fold(str(s or ""))))

def terms(s):
    return set(question_terms(str(s or ""))) - STOP

def doc_ids(p):
    d = p.get("document_id")
    return set(d if isinstance(d, list) else [d]) - {None}

def years(s):
    return set(re.findall(r"\b(?:19|20)\d{2}\b", str(s or "")))

def text_of(p):
    return " ".join(str(p.get(k) or "") for k in ("title", "content", "caption"))

def phrase(q, p):
    # Cụm trích dẫn trong query là tín hiệu query, không dùng qrels.
    parts = re.findall(r"«([^»]+)»", q)
    body = norm(text_of(p))
    return float(any(norm(s) and norm(s) in body for s in parts))

def proximity(qterms, text):
    seq = norm(text).split()
    matched = [(i, w) for i, w in enumerate(seq) if w in qterms]
    need = len({w for _, w in matched})
    if need < 2:
        return None
    counts = collections.Counter()
    left = 0
    span = len(seq) + 1
    for right, (pos, word) in enumerate(matched):
        counts[word] += 1
        while len(counts) == need:
            span = min(span, pos - matched[left][0] + 1)
            old = matched[left][1]
            counts[old] -= 1
            if counts[old] == 0:
                del counts[old]
            left += 1
    return need / span

def local_client():
    return QdrantClient(url="http://127.0.0.1:6333", timeout=45, check_compatibility=False)

def query_batch(client, collection, vectors, sparse=False, filters=None, limit=30):
    req = []
    for i, vec in enumerate(vectors):
        if sparse:
            vec = models.SparseVector(**query_vector(vec))
        req.append(models.QueryRequest(query=vec, using="bm25" if sparse else None,
                                       filter=filters[i] if filters else None, limit=limit,
                                       with_payload=False, with_vector=False))
    result = client.query_batch_points(collection, requests=req)
    return [[(str(p.id), float(p.score)) for p in response.points] for response in result]

def match_kind(kind):
    return models.Filter(must=[models.FieldCondition(key="kind", match=models.MatchValue(value=kind))])

def entity_filter(keys):
    return models.Filter(must=[models.FieldCondition(key="entities", match=models.MatchAny(any=keys))])

def embed(client, questions):
    response = client.post("http://127.0.0.1:8090/v1/embeddings",
        json={"model":"jina-clip-v2","dimensions":1024,"input":[{"text":PREFIX+q} for q in questions]})
    response.raise_for_status()
    data = response.json()
    if data.get("model") != "jina-clip-v2":
        raise ValueError("Sai model embedding")
    vecs = [x["embedding"] for x in sorted(data["data"],key=lambda x:x["index"])]
    if len(vecs) != len(questions) or any(len(v)!=1024 or not all(math.isfinite(x) for x in v) for v in vecs):
        raise ValueError("Embedding không đúng số lượng/chiều")
    return vecs

def label_text(q, base, pid, p, gold, gold_docs):
    method = base["generation_method"]
    ref = base.get("reference")
    txt = norm(text_of(p))
    source = pid in gold
    same_doc = bool(doc_ids(p) & gold_docs)
    if source:
        if method in ("staff_article_join","cross_year_join","topic_year_examples"):
            return 2, "verified_component_source"
        if isinstance(ref, str) and norm(ref) and norm(ref) in txt:
            return 3, "reference_present_in_source"
        if method == "publication_date" and str(p.get("published_at") or "").startswith(str(ref)):
            return 3, "publication_metadata"
        # Tiêu đề chứa học hàm/học vị và tên đơn vị tuyển dụng.
        if method in ("staff_title_degree","organization_title") and norm(ref) in norm(p.get("title")):
            return 3, "title_metadata"
        return None, "reference_unverified"
    if same_doc:
        if method == "publication_date" and str(p.get("published_at") or "").startswith(str(ref)):
            return 3, "same_document_publication_metadata"
        if isinstance(ref,str) and len(norm(ref))>=15 and norm(ref) in txt:
            return 3, "reference_present_in_other_chunk"
        # Chưa biết đoạn khác cùng bài có trả lời được hay không.
        return None, "same_document_unjudged"
    # Không coi mọi tài liệu ngoài qrels là negative.
    # Câu hỏi nêu bài cụ thể: sai bài và không chứa nội dung đáp án => liên quan yếu
    # hoặc không liên quan nếu các từ chủ đề hầu như không giao nhau.
    t = terms(base["question"])
    candidate_terms = terms(text_of(p))
    coverage = len(t & candidate_terms) / max(1,len(t))
    title_terms = terms(p.get("title"))
    title_cov = len(t & title_terms) / max(1,len(t))
    if isinstance(ref,str) and len(norm(ref))>=12 and norm(ref) in txt:
        return None, "possible_alternative_answer"
    if method in ("staff_role","staff_title_degree"):
        name = norm(re.split(r"\s+giữ chức vụ|\s+ghi học hàm", base["question"], maxsplit=1)[0].replace("Hồ sơ cán bộ của ",""))
        if name and name in txt:
            return None, "possible_same_person"
        if coverage <= .35 and title_cov <= .25:
            return 0, "different_person_low_overlap"
    if method in ("topic_year_examples","cross_year_join"):
        # Các ví dụ ngoài qrels có thể đúng; chỉ dùng ứng viên lệch năm và chủ đề.
        query_years = years(base["question"])
        if query_years and str(p.get("year")) not in query_years and coverage <= .25:
            return 0, "different_year_and_topic"
        return None, "non_exhaustive_reference"
    if method == "organization_title":
        if coverage <= .25 and title_cov <= .20:
            return 0, "unrelated_recruitment_terms"
        return None, "other_employer_may_match"
    if method == "staff_article_join":
        if coverage <= .25 and title_cov <= .20:
            return 0, "different_topic_and_source"
        return None, "other_source_unjudged"
    if coverage <= .25 and title_cov <= .25:
        return 0, "different_source_low_topic_overlap"
    if method in ("field_extraction","publication_date") and phrase(base["question"],p) == 0 and title_cov <= .35:
        return 1, "related_terms_different_named_article"
    return None, "uncertain_relevance"

def label_media(base, pid, p, gold, gold_docs):
    if base["category"] == "image":
        if pid in gold or doc_ids(p) & gold_docs:
            return 3, "same_article_image_metadata"
        # Câu yêu cầu ảnh thuộc bài cụ thể, khác bài và ít trùng chủ đề.
        t = terms(base["question"])
        cov = len(t & terms(text_of(p))) / max(1,len(t))
        if cov <= .25:
            return 0, "different_article_low_topic_overlap"
        return None, "possible_shared_visual_context"
    ref = base["reference"]
    if p.get("video_key") == ref.get("video_key"):
        if abs(float(p["timestamp"]) - float(ref["timestamp"])) <= .001:
            return 3, "exact_video_timestamp_metadata"
        return 1, "same_video_other_timestamp"
    return 0, "different_video_key"

def base_features(q,p,concepts):
    qt = set(question_terms(q))
    body = text_of(p)
    tokens = set(question_terms(body))
    ts = set(question_terms(str(p.get("title") or "")))
    qyears = years(q)
    py = p.get("year")
    candidate_years = {str(y) for y in (py if isinstance(py,list) else [py]) if y is not None}
    return {
        "keyword_coverage":len(qt & tokens)/max(1,len(qt)),
        "title_coverage":len(qt & ts)/max(1,len(qt)),
        "exact_phrase":phrase(q,p),
        "keyword_proximity":proximity(qt,body),
        "year_match":float(bool(qyears & candidate_years)) if qyears and candidate_years else None,
        "query_has_date":float(bool(qyears)),
        "concept_match_count":len(set(p.get("entities") or []) & set(concepts)),
        "query_has_concept":float(bool(concepts)),
    }

def rank_union(legs):
    pool = {}
    for name,hits in legs.items():
        for rank,(pid,score) in enumerate(hits,1):
            pool.setdefault(pid,{})[name]=(rank,score)
    order = sorted(pool,key=lambda p:(-sum(1/(60+r) for r,_ in pool[p].values()),p))
    return pool,order

def pair_rows(q,base,kind,legs,payloads,concepts):
    pool,order=rank_union(legs)
    gold={e["point_id"] for e in q["evidence"]}
    gold_docs={d for e in q["evidence"] for d in doc_ids(e)}
    features=FEATURES if kind=="text" else FRAME_FEATURES if kind=="video" else MEDIA_FEATURES
    for rr, pid in enumerate(order,1):
        if pid not in payloads:
            raise ValueError(f"Điểm live không có trong snapshot: {pid}")
        p=payloads[pid]
        hits=pool[pid]
        f=base_features(q["question"],p,concepts)
        for leg,(rank,score) in hits.items():
            f[leg+"_rank"]=rank
            f[leg+"_score"]=score
        f.update(rrf_score=sum(1/(60+r) for r,_ in hits.values()),rrf_rank=rr,retrieval_agreement=len(hits))
        if kind=="video":
            m=re.search(r"mốc\s+([0-9.]+)\s+giây",q["question"])
            f["timestamp_distance"]=abs(float(p["timestamp"])-float(m.group(1))) if m and p.get("timestamp") is not None else None
        label,reason=(label_text(q,base,pid,p,gold,gold_docs) if kind=="text" else label_media(base,pid,p,gold,gold_docs))
        yield {"query_id":q["query_id"],"group_id":q["group_id"],"category":q["category"],"ranker":kind,
               "candidate_id":pid,"chunk_id":p.get("chunk_id"),"media_key":p.get("media_key"),
               "video_key":p.get("video_key"),"timestamp":p.get("timestamp"),"document_id":p.get("document_id"),
               "label":label,"label_reason":reason,"label_status":"silver_rule" if label is not None else "unjudged",
               "features":{k:f.get(k) for k in features}}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--golden",type=Path,default=Path("eval/ltr_golden_v1.jsonl"))
    parser.add_argument("--export-dir",type=Path,default=Path("/tmp"))
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--batch",type=int,default=32)
    parser.add_argument("--limit",type=int,default=30)
    parser.add_argument("--max-queries",type=int,default=None)
    args=parser.parse_args()
    data=read_jsonl(args.golden)
    byid={r["query_id"]:r for r in data}
    eligible=[r for r in data if r["answerable"] is True and r["evidence"]]
    # Trộn theo category một cách cố định: checkpoint sớm có đủ loại câu.
    eligible.sort(key=lambda r:hashlib.sha256(r["query_id"].encode()).digest())
    if args.max_queries is not None:
        eligible=eligible[:args.max_queries]
    snapshots={k:{r["id"]:r["payload"] for r in read_jsonl(args.export_dir/f"ltr_{k}_points.jsonl")} for k in ("text","image","ocr")}
    qd=local_client()
    for k,col in (("text",TEXT),("image",IMAGE),("ocr",OCR)):
        if qd.get_collection(col).points_count!=len(snapshots[k]):
            raise ValueError(f"Snapshot và index lệch số lượng: {col}")
    # Concept keys đã đồng bộ từ PG vào payload. Không dựng lại graph.
    from sict_crawler.service.graph.graph import Entity,Gazetteer
    keys={x for p in snapshots["text"].values() for x in p.get("entities") or [] if isinstance(x,str) and x.startswith("concept:")}
    gaz=Gazetteer([Entity(kind="concept",key=k.removeprefix("concept:"),name=k.removeprefix("concept:")) for k in sorted(keys)])
    media_map=collections.defaultdict(list)
    for pid,p in snapshots["image"].items():
        if p.get("kind")=="image":
            media_map[("image",p.get("media_key"))].append(pid)
        elif p.get("kind")=="video_frame":
            media_map[("video",p.get("video_key"))].append(pid)
    args.out.parent.mkdir(parents=True,exist_ok=True)
    done=set()
    if args.out.exists():
        # Checkpoint từng query nguyên vẹn (một dòng gồm tất cả ứng viên).
        done={r["query_id"] for r in read_jsonl(args.out)}
    todo=[r for r in eligible if r["query_id"] not in done]
    print(f"Local corpus verified; {len(keys)} concept keys; {len(done)} done, {len(todo)} remaining",flush=True)
    with httpx.Client(timeout=180) as hc,args.out.open("a",encoding="utf-8") as out:
        for start in range(0,len(todo),args.batch):
            batch=todo[start:start+args.batch]
            qs=[r["question"] for r in batch]
            vs=embed(hc,qs)
            ix=[i for i,r in enumerate(batch) if r["category"] not in ("image","video")]
            media=[i for i,r in enumerate(batch) if r["category"] in ("image","video")]
            concepts={i:["concept:"+e.key for e in gaz.match(qs[i])] for i in ix}
            groups={}
            if ix:
                d=query_batch(qd,TEXT,[vs[i] for i in ix],limit=args.limit)
                b=query_batch(qd,TEXT,[qs[i] for i in ix],sparse=True,limit=args.limit)
                gx=[i for i in ix if concepts[i]]
                graph=dict(zip(gx,query_batch(qd,TEXT,[vs[i] for i in gx],filters=[entity_filter(concepts[i]) for i in gx],limit=args.limit))) if gx else {}
                for j,i in enumerate(ix):
                    groups[i]={"dense":d[j],"bm25":b[j],"graph":graph.get(i,[])}
            if media:
                d=query_batch(qd,IMAGE,[vs[i] for i in media],filters=[match_kind("image" if batch[i]["category"]=="image" else "video_frame") for i in media],limit=args.limit)
                b=query_batch(qd,OCR,[qs[i] for i in media],sparse=True,limit=args.limit)
                for j,i in enumerate(media):
                    kind=batch[i]["category"]
                    mapped={}
                    for oid,score in b[j]:
                        p=snapshots["ocr"][oid]
                        key=p.get("media_key") if kind=="image" else p.get("video_key")
                        if p.get("media_kind")!=kind or not key:
                            continue
                        for pid in media_map.get((kind,key),[]):
                            mapped.setdefault(pid,score)
                    # Caption rank ở cấp ảnh; các frame cùng video chia sẻ tín hiệu caption.
                    groups[i]={"dense":d[j],"caption_bm25":list(mapped.items())[:args.limit]}
            for i,q in enumerate(batch):
                base=byid.get(q.get("variant_of"),q)
                kind=q["category"] if q["category"] in ("image","video") else "text"
                rows=list(pair_rows(q,base,kind,groups[i],snapshots["text" if kind=="text" else "image"],concepts.get(i,[])))
                write_line(out,{"query_id":q["query_id"],"pairs":rows})
                out.flush()
                done.add(q["query_id"])
            print(f"Collected {len(done)}/{len(eligible)} queries",flush=True)

if __name__=="__main__":
    main()
