# Golden Dataset LTR v1 — Multimodal RAG SICT

Ngày tạo: 30/11/2026. Trạng thái: bản nháp tự động, cần duyệt ngữ nghĩa và nhãn.
Bộ riêng phục vụ LambdaMART; giữ nguyên bộ RAGAS chính `eval/multimodal_v1.jsonl`.

| Nhóm | Số lượng |
|---|---:|
| Fact | 250 |
| Entity | 150 |
| Event | 100 |
| Relationship / Multi-hop | 100 |
| List / Aggregation | 80 |
| Metadata / Temporal | 70 |
| Image retrieval | 60 |
| Video retrieval | 60 |
| Audio retrieval (blocked) | 40 |
| Ambiguous / Out-of-scope | 50 |
| Alias / Typo / Không dấu | 40 |
| **Tổng** | **1000** |

## Nguồn và cách sinh

Export Qdrant v3 local ngày 30/11/2026:
- `/tmp/ltr_text_points.jsonl`: 16.653 điểm; SHA256 `c1b7dc09c6af1bf88aa81f4061111a9a63d2668e46714ae393467a56d0209dc6`.
- `/tmp/ltr_image_points.jsonl`: 6.056 điểm; SHA256 `bcd316b9aedd45e4cd3572e42d90cf79f1204d12cd18a3c72f99b6a80ea39f2f`.
- `/tmp/ltr_ocr_points.jsonl`: 5.993 điểm; SHA256 `f81d045f64ef466769825cdafd2333365cd6708d14150531d3f9b3286e0167ef`. Export OCR có trong snapshot, v1 chưa dùng OCR để sinh câu hỏi.

Sinh câu theo trường thông tin thực trong bài viết, hồ sơ nghề nghiệp công khai của giảng viên, tiêu đề, ngày xuất bản, cặp nguồn và metadata ảnh/video. Seed 20261130. Không lấy bảng sinh viên/điểm thi từ tệp đính kèm hay thư mục review. Bộ lọc chuỗi loại email, số điện thoại và một số trường nhạy cảm; vẫn cần kiểm tra thủ công trước khi chia sẻ.

- 910 câu có bằng chứng tham chiếu thực, 25 ngoài phạm vi, 25 cần làm rõ, 40 câu audio chưa có nguồn.
- Ảnh: 60 media_key khác nhau, câu hỏi dựa trên bài chứa ảnh; nguồn là ví dụ hợp lệ tiềm năng. Cần duyệt ảnh và các ảnh liên quan khác trước khi gán nhãn.
- Video: 60 frame thực tại timestamp khác nhau trên 17 video; chưa xác nhận nội dung hình ảnh, chưa có transcript/đoạn audio. Cần kiểm tra frame bằng mắt. Fusion hiện gộp theo video_key; muốn rank từng frame cần thu ứng viên ở cấp frame trước khi gộp.
- Audio: 40 câu dự kiến, `status=blocked`, không có evidence, `answerable=null`. Cần bổ sung audio/segment index và xác minh âm thanh trước khi sử dụng.
- Multi-hop gồm 56 câu nối hồ sơ với bài nhắc tên cán bộ (lọc danh xưng để giảm trùng tên) và 44 câu tổng hợp hai bài theo chủ đề/năm. Cần xác nhận danh tính và ngữ nghĩa từng cặp.
- List là ví dụ có bằng chứng, không phải danh sách đầy đủ. Metadata/Temporal dùng ngày đăng bài, phân biệt với ngày sự kiện.
- Câu sinh theo mẫu có xu hướng chứa tiêu đề nguồn, cần bổ sung cách hỏi tự nhiên và hard negatives khi duyệt. Câu ảnh/video hiện là text-to-media, chưa có ảnh đầu vào.
- Biến thể alias/typo/không dấu liên kết với câu gốc bằng `variant_of`.

## Schema

Mỗi dòng JSONL là một query: `query_id`, `category`, `question`,
`query_modality`, `status`, `answerable`, `reference`, `evidence`,
`generation_method`, `group_id`. Evidence chứa collection, point_id,
document_id, title, URL, chunk_id hoặc media_key, video_key và timestamp khi phù hợp.
`reference` là đáp án/bằng chứng dự kiến hoặc hướng xử lý, cần duyệt.

`group_id` nối các câu chia sẻ document hoặc video và các biến thể. Chia train/val/test theo nhóm sau khi duyệt; rà soát chồng nguồn/câu với bộ RAGAS và các tập đánh giá retrieval trước khi train. Một số nhóm lớn do nối nhiều nguồn; phải kiểm tra phân bố khi chia.

## Chuyển thành query–candidate pairs

Khi được phép chạy retrieval, lấy khoảng 10–30 ứng viên thực mỗi câu từ các nhánh retrieval, ghi lại candidate_id/chunk_id (hoặc media_key và timestamp), query_id, group_id, feature và label. Giữ cả hard negatives. Không suy ra label 0 từ việc ứng viên không xuất hiện trong evidence nháp.

Các feature dự kiến: dense_score/rank, bm25_score/rank, rrf_score/rank,
graph_score, entity_match, alias_match, exact_phrase, keyword_coverage,
keyword_proximity, title_match, year_match, retrieval_agreement,
query_has_entity, query_has_date. Tầng fusion hiện có RRF, dense và leg_ranks;
BM25 score từng nhánh và các feature chưa xuất phải bổ sung instrumentation
trước khi thu dataset. Graph v3 là concept graph theo luật. Dữ liệu thiếu dùng null/NaN nhất quán giữa train và inference; không tạo score giả.

Gán nhãn sau khi đọc nội dung ứng viên: 3 = bằng chứng trực tiếp, 2 = bằng chứng một phần quan trọng, 1 = liên quan nhưng không trả lời, 0 = không liên quan.
Câu ngoài phạm vi/draft thiếu thông tin dùng để kiểm tra abstention; các nhóm toàn 0
không có cặp ưu tiên cho LambdaMART. Không dùng audio blocked để train.

## Tái tạo và kiểm tra offline

```bash
python3 scripts/build_ltr_golden_v1.py --export-dir /tmp --output /tmp/ltr_rebuild.jsonl
python3 scripts/validate_ltr_golden.py --export-dir /tmp
```

Script sinh mở file output theo chế độ tạo mới để tránh ghi đè. Cần giữ đúng
snapshot export nếu tái tạo. Validator kiểm quota, ID, câu trùng, bằng chứng thực,
media unit và liên kết nhóm; không đánh giá mức liên quan ngữ nghĩa.
Không chạy RAGAS, benchmark, embedding, VM, CD hoặc S3.
