# Dataset LambdaMART — SICT

`golden_dataset.json` chứa đủ 1.000 câu hỏi theo 11 nhóm, reference, evidence và trạng thái chia tập. Ảnh/video chỉ lưu ID, URL media gốc (`media_url`), URL bài viết SICT (`article_urls`), `media_key`, `point_id`, `video_key` và timestamp giây. Không nhúng file media hoặc vector embedding.

## Tập xếp hạng hiện hành

Ba Parquet trong `training/` giữ đủ 57.407 cặp ứng viên thực tế. Chỉ dùng dòng `eligible = true` theo split tương ứng.

| Ranker | Train (query/pair) | Valid | Test |
|---|---:|---:|---:|
| Text | 327 / 5.088 | 69 / 1.126 | 70 / 1.071 |
| Image | 29 / 822 | 6 / 158 | 6 / 108 |
| Video | 0 / 0 | 0 / 0 | 0 / 0 |
| Tổng | 356 / 5.910 | 75 / 1.284 | 76 / 1.179 |

507 nhóm rankable, 8.373 pairs đủ điều kiện kỹ thuật. 14.413 pairs từng eligible đã loại sau rà soát nguồn và nhóm xếp hạng. Cột `quality_exclusion_reason` giải thích lý do. Nguồn positive (mọi grade > 0) không trùng split; mọi candidate eligible đều không trùng nguồn eval cũ hoặc nguồn positive split khác. Nguồn chỉ có grade 0 có thể xuất hiện ở nhiều split. Quy tắc ưu tiên nguồn evidence gốc, sau đó grade mạnh nhất và tần suất positive chuẩn hóa theo số query từng split. Các split của nhóm còn hợp lệ được giữ nguyên.

## Chất lượng và provenance

- 12.993 pairs đã review (30 AI đọc nguồn, 12.963 kiểm tra theo quy tắc metadata), 6.392 nhãn thay đổi; 0 nhãn Gold do người duyệt. Text eligible còn 6.943 silver pairs. Image eligible được review metadata, chưa xác nhận ngữ nghĩa ảnh. `original_label*` giữ nhãn ban đầu.
- 7 reference được sửa từ nguồn, 1 reference sai ý bị đánh dấu invalid và đã nằm trong nhóm cách ly. `quality/reference_review.jsonl` lưu lịch sử.
- `quality/human_review_queue.jsonl` còn 10.193 cặp cần duyệt, gồm các candidate chưa có nhãn. Không hiển thị điểm retrieval hoặc nhãn cũ trong queue.
- `quality/text_positive_source_audit*.json*` kiểm tra reference/metadata/ID evidence của text grade 2–3; không thay thế đánh giá ngữ nghĩa.
- HTTP audit ngày 30/11/2026: 2.619/2.619 URL-kind checks thành công (692 bài viết, 1.910 ảnh, 17 trang embed); tập golden 154/154. 17/17 video trả metadata oEmbed. Chưa kiểm chứng playback, timestamp thực tế hoặc khả năng truy cập trong tương lai.
- `quality/video_source_inventory.json`: 175 frame từ 17 video, tất cả có nguồn bài viết trùng eval cũ. Không có tập video độc lập trong index hiện tại; 60 query video và 3.176 pairs vẫn giữ để audit. Audio chưa có index (40 query).
- `quality/final_validation.json` và `manifest.json` ghi số lượng, chính sách cách ly, kết quả kiểm tra. Chưa chứng minh offline/production feature parity.

## Đọc dữ liệu

```python
import json
import pyarrow.parquet as pq

path = 'dataset/training/text_ranking.parquet'
features = json.loads(pq.read_schema(path).metadata[b'feature_names'])
train = pq.read_table(path, filters=[('eligible', '=', True), ('split', '=', 'train')]).to_pandas()
train = train.sort_values(['query_id', 'candidate_id'])
X = train[features].to_numpy(dtype='float32')
y = train['label'].to_numpy(dtype='int32')
group = train.groupby('query_id', sort=False).size().to_numpy(dtype='int32')
assert group.sum() == len(y)
```

Giữ missing feature là NaN khi chuyển sang mảng số. Các file NPZ và candidate audit trong `eval/ltr_training_v1` là baseline lịch sử, không dùng làm tập hiện hành sau review. Feature và nhãn gốc đã đối chiếu toàn bộ với candidate audit. Chưa train model; `models/` chỉ lưu trọng số sau khi thực sự huấn luyện. Không sử dụng video ranker khi chưa có dữ liệu độc lập.

Script `scripts/export_ltr_dataset.py` tái xuất baseline sang thư mục mới; `scripts/review_ltr_dataset.py` áp dụng review ban đầu và cần các input review trong /tmp; `scripts/finalize_ltr_quality.py` áp dụng một lần lên bản mixed_reviewed_silver trước finalization, cần snapshot Qdrant đã export trong /tmp. Kết quả review đã được lưu theo ID trong quality. Không chạy lại trên bản đã finalize.
