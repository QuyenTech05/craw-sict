"""Sinh bộ câu hỏi LTR nháp từ bản export Qdrant v3 (không gọi retrieval)."""
import argparse
import collections
import hashlib
import json
import random
import re
import unicodedata
from pathlib import Path

QUOTAS = {
    "fact": 250, "entity": 150, "event": 100, "multi_hop": 100,
    "list": 80, "temporal": 70, "image": 60, "video": 60,
    "audio": 40, "ambiguous_oos": 50, "alias_typo": 40,
}
COLLECTIONS = {"text": "sict_text_v3", "image": "sict_image_v3", "ocr": "sict_ocr_v3"}
RNG = random.Random(20261130)

def clean(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()

def fold(text):
    return "".join(c for c in unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
                   if unicodedata.category(c) != "Mn")

def normalized(text):
    return re.sub(r"[^\w]+", " ", unicodedata.normalize("NFC", text).casefold()).strip()

def safe(text):
    return (len(text) <= 480 and not re.search(r"@|\b(?:\d[ .-]?){9,}\b|\b(?:mã sinh viên|mã sv|số căn cước|ngày sinh|điểm thi|số điện thoại)\b", text, re.I))

def load(path):
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]

def payload(row):
    return row["payload"]

def title(row):
    return clean(payload(row).get("title"))

def body(row):
    return re.sub(r"^\[[^\]]*\]\s*", "", payload(row).get("content") or "", count=1)

def evidence(row, modality="text"):
    p = payload(row)
    result = {"collection": COLLECTIONS[modality], "point_id": row["id"],
              "document_id": p.get("document_id"), "title": title(row)}
    if modality == "text":
        result.update(chunk_id=p.get("chunk_id"), url=p.get("url"), published_at=p.get("published_at"), year=p.get("year"))
    else:
        result.update(media_key=p.get("media_key"), url=p.get("url"),
                      page_urls=p.get("page_urls") or [p.get("page_url")])
        if p.get("video_key"):
            result.update(video_key=p["video_key"], timestamp=p.get("timestamp"))
    return result

def shuffled(items):
    items = list(items)
    RNG.shuffle(items)
    return items

def distinct_docs(rows):
    seen = set()
    for r in rows:
        key = payload(r)["document_id"]
        if key not in seen:
            seen.add(key)
            yield r

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export-dir", type=Path, default=Path("/tmp"))
    parser.add_argument("--output", type=Path, default=Path("eval/ltr_golden_v1.jsonl"))
    args = parser.parse_args()
    sources = {k: args.export_dir / f"ltr_{k}_points.jsonl" for k in COLLECTIONS}
    text, images, ocr = (load(sources[k]) for k in ("text", "image", "ocr"))
    public = [r for r in text if payload(r).get("doc_type") in ("article", "page")
              and payload(r).get("kind") == "text" and title(r) and safe(title(r))]
    articles = [r for r in public if payload(r).get("doc_type") == "article"]
    docs = list(distinct_docs(sorted(public, key=lambda r: (payload(r)["document_id"], payload(r).get("idx") or 0))))
    used = set()
    rows = []
    counts = collections.Counter()
    def add(category, question, refs=(), reference=None, **extra):
        question = clean(question)
        key = normalized(question)
        if counts[category] >= QUOTAS[category] or not key or key in used:
            return False
        if not safe(question):
            return False
        used.add(key)
        counts[category] += 1
        row = {"query_id": f"ltr-{len(rows)+1:04d}", "category": category,
               "question": question, "query_modality": "text",
               "status": "draft", "answerable": True, "reference": reference,
               "evidence": list(refs), **extra}
        rows.append(row)
        return row

    # Sự kiện: khai thác ngày, địa điểm, mục đích hoặc tên sự kiện từ bài.
    event_re = re.compile(r"hội thảo|hội nghị|ngày hội|cuộc thi|tọa đàm|lễ |giao lưu|ký kết|workshop|seminar|hackathon|festival|giải đấu", re.I)
    dates = re.compile(r"(?:ngày\s+)?\d{1,2}\s*[/.-]\s*\d{1,2}\s*[/.-]\s*20\d{2}|ngày\s+\d{1,2}\s+tháng\s+\d{1,2}\s+năm\s+20\d{2}", re.I)
    def lines(r):
        t = body(r)
        return [clean(x) for x in re.split(r"\n+|(?<=[.!?])\s+(?=[A-ZÀ-Ỹ])", t)
                if 12 <= len(clean(x)) <= 480 and safe(clean(x))]
    # Tập ứng viên theo trường thông tin có thật, bỏ các đoạn chỉ có tiêu đề.
    field_specs = [
        (r"(?:thời gian|hạn)\s+(?:đăng ký|nộp hồ sơ|nhận hồ sơ)\s*[:：]", "Thời hạn/thời gian đăng ký được quy định ra sao"),
        (r"(?:thời gian|lịch)\s+(?:tổ chức|diễn ra|thi|phỏng vấn|học)\s*[:：]", "Mốc thời gian thực hiện được thông báo như thế nào"),
        (r"(?:địa điểm|địa chỉ)\s*[:：]", "Địa điểm được nêu ở đâu"),
        (r"(?:đối tượng|điều kiện tham gia|điều kiện dự tuyển)\s*[:：]", "Đối tượng hoặc điều kiện tham gia là gì"),
        (r"(?:mức lương|thu nhập|học phí|lệ phí|kinh phí)\s*[:：]", "Mức chi phí hoặc thu nhập được công bố là bao nhiêu"),
        (r"(?:số lượng|chỉ tiêu)\s*[:：]", "Số lượng hoặc chỉ tiêu được công bố là bao nhiêu"),
        (r"(?:mã CTĐT|mã ngành)\s*[:：]", "Mã chương trình hoặc mã ngành là gì"),
        (r"(?:thời lượng|thời gian đào tạo)\s*[:：]", "Thời gian đào tạo được quy định ra sao"),
        (r"(?:quyền lợi|yêu cầu công việc|yêu cầu ứng viên)\s*[:：]", "Yêu cầu hoặc quyền lợi được nêu như thế nào"),
    ]
    fact_pool = []
    event_pool = []
    for r in shuffled(articles):
        t = title(r)
        is_event = bool(event_re.search(t))
        for line in lines(r):
            if normalized(line) == normalized(t):
                continue
            for pattern, q in field_specs:
                match = re.search(pattern, line, re.I)
                if match and len(line[match.end():].strip()) >= 3:
                    fact_pool.append((r, f'{q} theo bài «{t}»?', line))
                    break
            else:
                # Câu có mục đích rõ ràng hoặc một mốc ngày trong nội dung.
                if re.search(r"\b(?:nhằm|với mục đích|mục tiêu là)\b", line, re.I) and len(line) >= 55:
                    fact_pool.append((r, f'Hoạt động được giới thiệu trong «{t}» nhằm mục đích gì?', line))
                elif dates.search(line) and re.search(r"diễn ra|tổ chức|bắt đầu|kết thúc|đăng ký|nộp hồ sơ|khai mạc|phát động", line, re.I):
                    fact_pool.append((r, f'Nội dung «{t}» nêu mốc thời gian thực hiện nào?', line))
            if is_event and len(line) >= 45:
                if dates.search(line) and re.search(r"diễn ra|tổ chức|khai mạc|phát động|đã", line, re.I):
                    event_pool.append((r, f'Sự kiện «{t}» diễn ra vào thời điểm nào theo nội dung bài?', line))
                elif re.search(r"\b(?:nhằm|mục đích|mục tiêu)\b", line, re.I):
                    event_pool.append((r, f'Mục đích của sự kiện «{t}» là gì?', line))
                elif re.search(r"\b(?:tại|ở)\b", line, re.I) and re.search(r"tổ chức|diễn ra|khai mạc|được tổ chức", line, re.I):
                    event_pool.append((r, f'Bài «{t}» mô tả địa điểm hoặc bối cảnh tổ chức sự kiện thế nào?', line))
    for category, pool in [("fact", fact_pool), ("event", event_pool)]:
        seen = set()
        for r, q, answer in shuffled(pool):
            d = payload(r)["document_id"]
            if d in seen:
                continue
            if add(category, q, [evidence(r)], answer, generation_method="field_extraction"):
                seen.add(d)
        # Dự phòng khi một bài không có trường chuẩn: trích câu mở đầu mô tả hoạt động.
        for r in shuffled(docs):
            if counts[category] >= QUOTAS[category]:
                break
            d = payload(r)["document_id"]
            if d in seen or (category == "event" and not event_re.search(title(r))):
                continue
            candidates = [s for s in lines(r) if len(s) >= 60 and normalized(s) != normalized(title(r))
                          and not s.startswith("[") and not re.search(r"tải về tại đây|xem chi tiết tại", s, re.I)]
            if candidates and add(category, f'Bài «{title(r)}» cung cấp thông tin gì về hoạt động được đề cập?',
                                  [evidence(r)], candidates[0], generation_method="opening_sentence"):
                seen.add(d)

    # Hồ sơ cán bộ công khai: chỉ lấy đơn vị/chức vụ, không sao chép liên hệ.
    staff = {}
    for r in text:
        p = payload(r)
        if p.get("section") != "can-bo-giang-vien" or p.get("document_id") == 3 or p.get("doc_type") != "page":
            continue
        name = re.sub(r"^(?:(?:PGS|GS|TS|ThS)\.?\s*)+", "", title(r), flags=re.I).strip()
        if len(name.split()) < 2 or len(name) > 60:
            continue
        b = body(r)
        role = re.search(r"(?:Giảng viên(?: chính)?|Trưởng Khoa|Phó Trưởng Khoa|Trưởng phòng|Phó trưởng phòng|Giám đốc|Phó giám đốc)\s+(?:Khoa\s+)?[^|\n]{2,120}", b, re.I)
        if role:
            value = clean(re.split(r"Email\s*:|Google Scholar\s*:|ORCID\s*:|\bhttps?://|GIỚI THIỆU", role.group(), flags=re.I)[0]).strip(" -:;")
            if safe(value) and len(value) <= 100 and p["document_id"] not in staff:
                staff[p["document_id"]] = (r, name, value)
    print("staff", len(staff), "fact pool", len(fact_pool), "event pool", len(event_pool))
    for r, name, role in shuffled(staff.values()):
        add("entity", f'{name} giữ chức vụ hoặc công tác tại đơn vị nào theo hồ sơ cán bộ SICT?',
            [evidence(r)], role, generation_method="staff_role")
    # Tên đơn vị tuyển dụng hiện diện trong tiêu đề, câu hỏi yêu cầu xác định chủ thể.
    for r in shuffled(docs):
        if counts["entity"] >= QUOTAS["entity"]:
            break
        t = title(r)
        m = re.search(r"^(.{3,105}?)\s+(?:tuyển dụng|tuyển thực tập sinh|tuyển sinh viên thực tập|tuyển nhân viên|tuyển lập trình viên)", t, re.I)
        if m and re.search(r"công ty|tập đoàn|doanh nghiệp|trung tâm|ngân hàng|FPT|Samsung|Viettel|NTQ|VNPT", m.group(1), re.I):
            org = re.sub(r"\s+(?:hiện đang cần|đang cần|cần|thông báo|đang|có nhu cầu)$", "", m.group(1).strip(), flags=re.I)
            tail = t[m.end():].strip(" -–:")
            if tail and fold(org) not in fold(tail):
                year = payload(r).get("year")
                when = f" năm {year}" if year and str(year) not in tail else ""
                add("entity", f'Đơn vị nào có thông báo tuyển {tail.rstrip(" .!?")}{when} trên website SICT?',
                    [evidence(r)], org, generation_method="organization_title")
    for r, name, role in shuffled(staff.values()):
        degree = re.match(r"^(?:(?:PGS|GS|TS|ThS)\.?\s*)+", title(r), flags=re.I)
        if degree:
            add("entity", f'Hồ sơ cán bộ của {name} ghi học hàm hoặc học vị nào?',
                [evidence(r)], degree.group().strip(), generation_method="staff_title_degree")
    # Hồ sơ + bài viết cùng nhắc chính xác tên cán bộ (hai tài liệu riêng).
    staff_list = shuffled(staff.values())
    article_docs = list(distinct_docs(shuffled(articles)))
    article_text = [(r, fold(body(r))) for r in article_docs]
    links = []
    for r, name, role in staff_list:
        pattern = re.compile(r"(?<!\w)" + re.escape(fold(name)) + r"(?!\w)")
        matches = []
        for a, b in article_text:
            match = pattern.search(b)
            if not match or re.search(r"tuyển dụng|lịch thi|danh sách|cựu sinh viên", title(a), re.I):
                continue
            # Tránh nối nhầm người trùng tên: yêu cầu danh xưng nghề nghiệp ngay trước tên.
            prefix = b[max(0, match.start()-65):match.start()]
            if re.search(r"(?:pgs|gs|ts|ths|thay|co|giang vien)(?:[.\s]+(?:pgs|gs|ts|ths|thay|co|giang vien))*[.\s]*$", prefix):
                snippets = [line for line in lines(a) if pattern.search(fold(line)) and len(line) >= 35]
                if snippets:
                    matches.append((a, snippets[0]))
        for a, snippet in matches[:4]:
            links.append((r, name, role, a, snippet))
    print("staff/article links", len(links))
    for r, name, role, a, snippet in shuffled(links):
        add("multi_hop", f'{name} công tác tại đơn vị nào và được nhắc đến với vai trò hoặc hoạt động gì trong «{title(a)}»?',
            [evidence(r), evidence(a)], [role, snippet],
            generation_method="staff_article_join")
    # Nhóm chủ đề có dữ liệu thực, dùng cho câu hỏi tổng hợp và so sánh giữa hai năm.
    topics = {
        "hội thảo": r"hội thảo|seminar|workshop", "cuộc thi": r"cuộc thi|hackathon|olympic",
        "học bổng": r"học bổng", "tuyển dụng": r"tuyển dụng|tuyển thực tập",
        "tuyển sinh": r"tuyển sinh", "nghiên cứu khoa học": r"nghiên cứu khoa học|nckh",
        "hợp tác doanh nghiệp": r"hợp tác|ký kết|tham quan doanh nghiệp",
        "tốt nghiệp": r"tốt nghiệp|trao bằng", "việc làm": r"việc làm|nghề nghiệp",
        "trí tuệ nhân tạo": r"trí tuệ nhân tạo|\bAI\b", "an toàn thông tin": r"an toàn thông tin|an ninh mạng",
        "đăng ký học tập": r"đăng ký học|đăng ký tín chỉ", "đào tạo": r"đào tạo",
        "lịch nghỉ": r"lịch nghỉ|nghỉ lễ", "thực tập": r"thực tập",
    }
    groups = collections.defaultdict(list)
    for r in article_docs:
        year = payload(r).get("year")
        if not isinstance(year, int) or not 2015 <= year <= 2026:
            continue
        for topic, pattern in topics.items():
            if re.search(pattern, title(r), re.I):
                groups[(topic, year)].append(r)
    for (topic, year), group in shuffled(sorted(groups.items())):
        if len(group) >= 3:
            selected = group[:3]
            add("list", f'Cho ba ví dụ về bài viết liên quan đến {topic} được SICT đăng trong năm {year}?',
                [evidence(r) for r in selected], [title(r) for r in selected],
                generation_method="topic_year_examples", reference_scope="examples_not_exhaustive")
    # So sánh hai nguồn có cùng chủ đề, khác năm; bằng chứng là tiêu đề và năm công bố.
    for topic in shuffled(topics):
        ys = sorted(y for t,y in groups if t == topic)
        pairs = [(a,b) for a in ys for b in ys if a < b]
        for y1,y2 in shuffled(pairs)[:12]:
            a,b = groups[(topic,y1)][0], groups[(topic,y2)][0]
            add("multi_hop", f'Nêu một hoạt động hoặc thông báo về {topic} đăng năm {y1} và một nội dung cùng chủ đề đăng năm {y2} tại SICT?',
                [evidence(a), evidence(b)], [title(a), title(b)],
                generation_method="cross_year_join", reference_scope="examples_not_exhaustive")
    # Thời gian metadata: phân biệt ngày xuất bản với ngày diễn ra.
    for r in shuffled(docs):
        p = payload(r)
        date = p.get("published_at")
        if isinstance(date, str) and re.match(r"20\d\d-\d\d-\d\d", date):
            add("temporal", f'SICT đăng bài «{title(r)}» vào ngày nào?',
                [evidence(r)], date[:10], generation_method="publication_date")

    # Ảnh: một media_key/điểm ảnh cho mỗi câu; nhiều ảnh có caption trùng, chọn khác bài.
    seen_media = set()
    seen_title = set()
    for r in shuffled(images):
        p = payload(r)
        t = title(r)
        k = p.get("media_key")
        if p.get("kind") != "image" or not k or k in seen_media or normalized(t) in seen_title or not safe(t):
            continue
        if add("image", f'Cho xem hình ảnh minh họa trong bài «{t}»?',
               [evidence(r, "image")], t, target_modality="image", generation_method="image_page_metadata",
               reference_scope="one_example", media_review="pending_visual_check"):
            seen_media.add(k)
            seen_title.add(normalized(t))

    # Video: frame có timestamp thực, phân bổ đều qua các video, chưa xác nhận hình ảnh.
    video_groups = collections.defaultdict(list)
    for r in images:
        p = payload(r)
        if p.get("kind") == "video_frame" and p.get("video_key") and isinstance(p.get("timestamp"), (int,float)) and safe(title(r)):
            video_groups[p["video_key"]].append(r)
    video_keys = sorted(video_groups)
    for k in video_keys:
        video_groups[k] = sorted(video_groups[k], key=lambda r: payload(r)["timestamp"])
    seen_frames = set()
    for i in range(max(map(len, video_groups.values()), default=0)):
        for k in video_keys:
            group = video_groups[k]
            if i >= len(group):
                continue
            r = group[i]
            ts = payload(r)["timestamp"]
            stamp = f"{ts:.3f}".rstrip("0").rstrip(".")
            if (k,ts) in seen_frames:
                continue
            if add("video", f'Tìm khung hình tại mốc {stamp} giây của video «{title(r)}»?',
                   [evidence(r, "image")], {"video_key":k,"timestamp":ts}, target_modality="video_frame",
                   generation_method="frame_timestamp", media_review="pending_visual_check"):
                seen_frames.add((k,ts))
    # Không có audio index: giữ đúng quota, có câu hỏi dự kiến nhưng không có evidence giả.
    audio_templates = [
        'Trong video «{}», phần mở đầu người dẫn giới thiệu nội dung gì?',
        'Tìm đoạn âm thanh trong «{}» trình bày chủ đề chính.',
        'Trong «{}», phần kết thúc có lời tổng kết nào?',
    ]
    for template in audio_templates:
        for k in video_keys:
            t = title(video_groups[k][0])
            add("audio", template.format(t), answerable=None, status="blocked",
                target_modality="audio_segment", blocked_reason="no_audio_assets_or_audio_index",
                generation_method="prospective_audio_query", source_video_key=k)

    oos = [
        "Thời tiết tại Đà Nẵng ngày mai thế nào?", "Giá Bitcoin hiện tại là bao nhiêu?",
        "Lịch chiếu phim tại Hà Nội tối nay?", "Kết quả xổ số miền Bắc hôm nay?",
        "Đội nào vô địch giải bóng đá Anh mùa này?", "Công thức làm bánh tiramisu?",
        "Cách chăm sóc cây hoa hồng trong chậu?", "Tỷ giá đô la Mỹ hôm nay?",
        "Chuyến tàu từ Paris đến Lyon khởi hành lúc nào?", "Giá vé tham quan bảo tàng Louvre?",
        "Dự báo bão trên biển Caribe tuần tới?", "Cách làm món canh chua cá lóc?",
        "Lịch phát sóng chương trình truyền hình tối nay?", "Cách thay pin điều khiển TV?",
        "Địa chỉ nhà hàng chay ở Đà Lạt?", "Giá vàng hôm nay ở thành phố Hồ Chí Minh?",
        "Kết quả bầu cử tại một tỉnh ở Canada?", "Lịch thủy triều ở Vũng Tàu ngày mai?",
        "Cách đan khăn len cho mùa đông?", "Điểm du lịch nổi tiếng ở Iceland?",
        "Giá vé tàu điện ngầm Tokyo hôm nay?", "Lịch thi đấu quần vợt quốc tế tuần tới?",
        "Cách sửa vòi nước bị rò rỉ?", "Công thức pha cà phê sữa đá?",
        "Lịch mở cửa sở thú Singapore hôm nay?",
    ]
    ambiguous = [
        "Học phí bao nhiêu?", "Khi nào bắt đầu?", "Thầy ấy dạy môn nào?",
        "Cô đó làm ở khoa nào?", "Nộp ở đâu?", "Lịch thi thế nào?",
        "Cho xem ảnh buổi đó.", "Video này dài bao lâu?", "Đăng ký cái này ở đâu?",
        "Kết quả cuộc thi thế nào?", "Ai là người phụ trách?", "Có được nghỉ không?",
        "Mã ngành là gì?", "Có bao nhiêu người tham gia?", "Chương trình kéo dài mấy năm?",
        "Hội thảo diễn ra hôm nào?", "Đơn vị đó ở đâu?", "Đợt này tuyển bao nhiêu?",
        "Bao giờ hết hạn?", "Cho xem thông báo mới.", "Cần chuẩn bị giấy tờ gì?",
        "Điều kiện được tham gia là gì?", "Học ở cơ sở nào?", "Có hỗ trợ kinh phí không?",
        "Cho tôi danh sách các thành viên.",
    ]
    for q in oos:
        add("ambiguous_oos", q, answerable=False, expected_behavior="out_of_scope",
            generation_method="manual_negative", reference="Câu hỏi ngoài phạm vi thông tin SICT.")
    for q in ambiguous:
        add("ambiguous_oos", q, answerable=None, expected_behavior="clarify",
            generation_method="manual_ambiguous", reference="Cần làm rõ đối tượng, thời điểm hoặc tài liệu.")

    # Biến thể giữ liên kết query gốc. Không dấu và viết tắt có thật trong tên trường.
    base = [r for r in rows if r["category"] in ("entity","fact","event") and r["answerable"]]
    for original in shuffled(base):
        question = original["question"]
        mode = counts["alias_typo"] % 3
        if mode == 0:
            variant = fold(question)
            method = "no_diacritics"
        elif mode == 1:
            variant = re.sub(r"website SICT|hồ sơ cán bộ SICT", "web SICT", question, flags=re.I)
            variant = re.sub(r"Công nghệ thông tin", "CNTT", variant, flags=re.I)
            variant = re.sub(r"Công nghệ phần mềm", "CNPM", variant, flags=re.I)
            method = "abbreviation"
        else:
            # Lỗi gõ từ phổ thông, không sửa tên riêng hay nội dung nguồn.
            variant = re.sub(r"(?i)\bthời\b", "thơi", question, count=1)
            if variant == question:
                variant = re.sub(r"(?i)\bđược\b", "đc", question, count=1)
            method = "typing_variant"
        if normalized(variant) == normalized(question):
            continue
        add("alias_typo", variant, original["evidence"], original["reference"],
            variant_of=original["query_id"], generation_method=method)

    print("counts", dict(counts))
    if counts != collections.Counter(QUOTAS):
        raise SystemExit(f"Thiếu quota: {dict(collections.Counter(QUOTAS)-counts)}")
    # Nhóm theo connected components của tài liệu: biến thể và câu chia sẻ nguồn
    # luôn cùng nhóm; chia train/validation/test sau khi duyệt và xem phân bố nhóm.
    parent = {}
    def root(k):
        parent.setdefault(k,k)
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k
    def union(a,b):
        parent[root(b)] = root(a)
    for r in rows:
        q = r["query_id"]
        root(q)
        for e in r["evidence"]:
            ds = e["document_id"]
            for d in ds if isinstance(ds,list) else [ds]:
                if d is not None:
                    union(q, f"doc:{d}")
        if r.get("variant_of"):
            union(q, r["variant_of"])
        for e in r["evidence"]:
            if e.get("video_key"):
                union(q, "video:"+e["video_key"])
    for r in rows:
        r["group_id"] = "grp-" + hashlib.sha256(root(r["query_id"]).encode()).hexdigest()[:12]
    with args.output.open("x", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False)+"\n")
    print("wrote", args.output, len(rows), "groups", len({r["group_id"] for r in rows}))

if __name__ == "__main__":
    main()
