# SICT Multimodal RAG

Hệ thống hỏi đáp có trích dẫn cho website [Trường Công nghệ Thông tin và Truyền thông, Đại học Công nghiệp Hà Nội](https://sict.haui.edu.vn/vn). Người dùng có thể hỏi bằng tiếng Việt, gửi ảnh hoặc kết hợp cả hai. Kết quả dẫn về bài viết, hình ảnh hoặc trang tài liệu liên quan đã được lập chỉ mục.

## Khả năng chính

- **Thu thập và lập chỉ mục đa phương thức.** Tách văn bản, bảng, tệp đính kèm, ảnh và khung hình video. OCR hỗ trợ đọc chữ từ ảnh và PDF scan.
- **Truy xuất lai có metadata.** Kết hợp tìm kiếm ngữ nghĩa bằng Jina‑CLIP v2 với BM25, gộp thứ hạng bằng RRF. API hỗ trợ lọc theo chuyên mục, loại tài liệu và khoảng năm.
- **Hỏi đáp từ nguồn.** FastAPI trả nguồn có trích dẫn qua `/query` và phát câu trả lời theo luồng SSE qua `/chat`.

## Kiến trúc

```mermaid
flowchart LR
    Site[Website SICT] --> Worker[Crawl và lập chỉ mục]
    Redis[(Redis)] <--> Worker
    Worker --> PG[(PostgreSQL)]
    Worker --> Media[(Kho media)]
    Worker --> Qdrant[(Qdrant)]
    Worker <--> Embed[Jina-CLIP v2 qua HTTP]
    User[Câu hỏi và ảnh] --> API[FastAPI]
    API <--> Embed
    Qdrant --> API
    PG --> API
    Media --> API
    API <--> LLM[Mô hình trả lời]
    API --> Answer[Câu trả lời và trích dẫn]
```

PostgreSQL lưu tài liệu và metadata, Redis giữ hàng đợi crawl và bộ nhớ đệm, Qdrant lưu vector cùng chỉ mục tìm kiếm. Ảnh và tệp nguồn dùng kho local khi phát triển hoặc kho đối tượng khi triển khai. API và worker gọi dịch vụ embedding qua HTTP. Ba collection v3 dùng vector 1024 chiều cho văn bản, ảnh và OCR.

## Chạy local

Cần Python 3.10 trở lên, `uv`, Docker Compose và endpoint embedding Jina‑CLIP v2 tương thích với index v3. Ví dụ dưới đây dùng dịch vụ embedding local ở cổng 8090 và cấu hình mặc định cho các kho dữ liệu. Đặt `EMBED_API_KEY` trong môi trường chạy API, trùng với khóa của dịch vụ embedding.

```bash
uv sync --locked --group dev --group api
docker compose up -d postgres redis qdrant

EMBED_API_BASE=http://127.0.0.1:8090/v1 \
  uv run --group api uvicorn sict_crawler.api.routes:app --host 127.0.0.1 --port 8000
```

- Mở giao diện tại [localhost:8000](http://localhost:8000/) và xem hợp đồng API tại [/docs](http://localhost:8000/docs).
- `/healthz` kiểm tra tiến trình API. `/readyz` kiểm tra khả năng kết nối PostgreSQL, Redis, Qdrant và dịch vụ embedding.
- Để có kết quả truy xuất, cần kho dữ liệu v3 đã nạp. Luồng nạp từ snapshot gồm `snapshot` → `compute` → `loader` trong `sict_crawler.pipeline`.
- Đặt `LLM_API_BASE`, `LLM_MODEL` và `LLM_API_KEY` để `/chat` sinh câu trả lời. Điểm truy cập `/query` trả nguồn và ngữ cảnh truy xuất.

### Ví dụ truy vấn

```bash
curl --fail --silent --show-error http://localhost:8000/query \
  -H 'Content-Type: application/json' \
  -d '{"question":"Trường có những ngành đào tạo nào?","top_k":5}'
```

`image` nhận chuỗi base64. `filters` hỗ trợ `sections`, `doc_types`, `year_from` và `year_to`.

## Bắt đầu đọc mã

| Đường dẫn | Vai trò |
| --- | --- |
| [`sict_crawler/api/`](sict_crawler/api/) | API, giao diện chat và luồng trả lời SSE |
| [`sict_crawler/service/retrieval/`](sict_crawler/service/retrieval/) | Truy xuất, xếp hạng, kiểm tra bằng chứng và trích dẫn |
| [`sict_crawler/pipeline/`](sict_crawler/pipeline/) | Tác vụ crawl, cập nhật tăng dần và nạp index |
| [`sict_crawler/service/embedding/`](sict_crawler/service/embedding/) | HTTP client và dịch vụ embedding ONNX Runtime |
| [`tests/`](tests/) | Kiểm thử Python và dữ liệu mẫu dùng trong kiểm thử |
| [`vercel/`](vercel/) | Hàm OCR, tác vụ batch và cầu nối đến API |

## Kiểm thử

```bash
uv run --group api --group dev pytest tests/ -q --ignore=tests/smoke_incremental.py
```

Kiểm thử khói `smoke_incremental.py` cần hạ tầng dev có index v3 và ghi dữ liệu trong lúc chạy.
