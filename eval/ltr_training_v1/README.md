# LambdaMART Training Dataset v1 — SICT

Ngày xuất: 30/11/2026. Đã thu đủ 910/910 query có nguồn và kiểm định cấu trúc toàn bộ dữ liệu. Nhãn relevance là **silver_rule** (gán tự động theo luật), chưa phải nhãn gold được chuyên gia duyệt. Bộ này dùng để huấn luyện thử nghiệm offline; cần duyệt relevance và kiểm tra feature parity với production trước khi triển khai.

## Dữ liệu

| Ranker | Train (query / pair) | Valid (query / pair) | Test (query / pair) | Features |
|---|---:|---:|---:|---:|
| Text | 341 / 14.010 | 73 / 2.811 | 73 / 3.199 | 17 |
| Image | 30 / 1.031 | 6 / 206 | 6 / 194 | 12 |
| Video frame | 0 / 0 | 0 / 0 | 0 / 0 | 13 |
| Tổng | 371 / 15.041 | 79 / 3.017 | 79 / 3.393 | — |

Tổng 57.407 cặp retrieval thực, 31.521 cặp có nhãn tự động và 25.886 cặp chưa có nhãn. Sau khi lọc theo nhóm nguồn, chỉ 529 query (21.451 pair) đủ điều kiện cho LambdaMART. Tỷ lệ mục tiêu 70/15/15 theo query, không chia ngẫu nhiên từng pair. `manifest.json` lưu số liệu, feature schema, fingerprint và giới hạn.

| Quyết định theo query | Số lượng |
|---|---:|
| Đủ điều kiện xếp hạng | 529 |
| Trùng nguồn hoặc query với bộ eval được bảo vệ | 321 |
| Không retrieve được ứng viên có label >= 2 | 31 |
| Không có cặp ưu tiên (cùng mức label) | 29 |
| Audio chưa có index | 40 |
| Mơ hồ / ngoài phạm vi | 50 |
| Tổng | 1.000 |

Cả 17 video trong index hiện tại đều có nguồn trùng với bộ eval cũ. 60 query video được giữ trong audit, loại khỏi các split. Các tệp video NPZ rỗng chỉ giữ schema; không đưa chúng vào `fit()`. Image chỉ có 30 query train và 6 query mỗi tập đánh giá, nên kết quả thử nghiệm có độ bất định cao. Text là ranker có dữ liệu nhiều nhất.

## File sử dụng

- `text/{train,valid,test}.npz`, `image/{train,valid,test}.npz`: ma trận số và group sizes.
- `video/*.npz`: schema rỗng do thiếu nhóm nguồn độc lập.
- `candidate_audit.jsonl.gz`: toàn bộ ứng viên kể cả chưa có nhãn và nhóm bị loại; lưu ID, feature, label, lý do gán nhãn.
- `query_splits.jsonl`: quyết định cho từng query, liên kết qua `query_id` với `../ltr_golden_v1.jsonl`.
- `manifest.json`: thống kê, SHA256, feature order, quy tắc split.

Mỗi NPZ chứa `X` (float32, missing = NaN), `y` (int32, 0–3), `group` (int32, số ứng viên liên tiếp theo query), `feature_names`, `query_id` và `candidate_id`. Hai mảng ID dùng để truy vết, không đưa vào feature matrix. Các nhãn không chắc chắn bị loại khỏi NPZ, vẫn giữ trong audit. Label 3: bằng chứng trực tiếp; 2: bằng chứng thành phần; 1: liên quan yếu; 0: không liên quan, theo luật của collector.

## Đọc trực tiếp bằng LightGBM

Chạy trong môi trường huấn luyện đã có NumPy và LightGBM, từ root repository. Ví dụ huấn luyện text ranker; không cần embedding lại corpus:

```python
from pathlib import Path
import numpy as np
from lightgbm import LGBMRanker

root = Path('eval/ltr_training_v1/text')
with np.load(root / 'train.npz', allow_pickle=False) as train, \
     np.load(root / 'valid.npz', allow_pickle=False) as valid:
    model = LGBMRanker(objective='lambdarank', random_state=42)
    model.fit(
        train['X'], train['y'], group=train['group'],
        feature_name=train['feature_names'].tolist(),
        eval_set=[(valid['X'], valid['y'])],
        eval_group=[valid['group']], eval_at=[1, 3, 5],
    )
```

Đây là ví dụ kết nối dataset, chưa huấn luyện model hoặc đo NDCG. Không dùng test để điều chỉnh hyperparameter. Đánh giá trên nhãn silver có thể phản ánh thiên lệch của luật gán nhãn thay vì relevance thực.

## Kiểm định offline

```bash
uv run --no-sync python scripts/validate_ltr_training_v1.py
```

Validator đối chiếu NPZ với audit, kiểm tra label, kiểu dữ liệu, feature order, group sizes, query/source/positive document overlap giữa các split và các nguồn eval đã biết. Không gọi Qdrant, embedding hoặc LLM. Bộ RAGAS chính giữ nguyên.

## Giới hạn cần xử lý trước khi gọi là gold

Các câu hỏi dựa trên nội dung/metadata thật nhưng nhiều câu sinh từ mẫu có chứa tiêu đề, nên có nguy cơ thiên lệch lexical. Nhãn tự động chưa được đọc và duyệt từng candidate, ảnh/video chưa được xác minh trực quan. Các feature hiện lấy từ collector offline (dense, sparse, RRF, concept và lexical); chưa có xác nhận đồng nhất với toàn bộ đường truy xuất production, bao gồm rewrite, router và aggregation. Các nhóm video có caption rank mở rộng đến frame. Cần có nguồn audio và nguồn video độc lập để hoàn thiện các modality đó. Việc sửa nhãn phải dựa trên nội dung ứng viên thực (truy vết bằng ID), giữ nguyên nhóm nguồn khi xuất lại, không mặc định ứng viên chưa duyệt là label 0.
