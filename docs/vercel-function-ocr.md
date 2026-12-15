# Vercel Function OCR on-demand

Code nằm ở `vercel/api/ocr.mjs` và `vercel/lib/ocr.mjs`. Chọn **Root Directory `vercel/`** khi tạo Vercel project. Project Node >=22, dependency `tesseract.js`, cấu hình function trong `vercel/vercel.json`. Ba entrypoint `api/ocr.mjs`, `api/ocr-batch.mjs`, `api/jobs.mjs` dùng `export default { fetch: handler }` để Vercel truyền Web `Request` và nhận Web `Response`. Đây là demo MVP, giới hạn timeout/size phải kiểm chứng trên gói Vercel thực trước khi public.

Với Fluid compute, lựa chọn Function Standard **2 GiB / 1 vCPU** trong Project Settings. Vercel quản lý CPU/RAM theo tier nên `vercel.json` chỉ chốt `maxDuration`, không đặt cứng `memory`.

## API và xác thực

`POST /api/ocr` yêu cầu header `Authorization: Bearer <MVP_OCR_TOKEN>`. Function chỉ nhận `image/png`, `image/jpeg`, `image/webp`, tối đa **3 MiB ảnh giải mã** và khoảng **4 MiB JSON/body**. Có thể gửi multipart `image` hoặc JSON:

```json
{"image_base64":"<base64-encoded-image>"}
```

Ngoài `image_base64` còn hỗ trợ `base64` và `image_url`. Với `image_url`, host phải thuộc `OCR_IMAGE_HOSTS`, dùng HTTPS, DNS trả IP public và không cho redirect tới host khác. Không nhận URL đến localhost/private IP. Response thành công:

```json
{"text":"Hội thảo công nghệ", "language":"vie+eng", "confidence":91.2, "elapsed_ms":1250, "request_id":"<uuid>"}
```

Tesseract.js tạo worker `vie+eng` theo request, dùng `TESSDATA_URL` nếu đặt, mặc định tải traineddata từ địa chỉ được khai báo trong code. Thời hạn OCR ở handler là **45 giây** trong Function tối đa **60 giây**. Lỗi validation trả 400/413/415/422, chưa cấu hình trả 503, timeout trả 504, lỗi OCR trả 502. Dữ liệu ảnh chỉ ở memory request, response có `Cache-Control: no-store`. Không dùng `/tmp` để giữ OCR lâu dài.

## Tích hợp retrieval

API gọi `add_query_ocr` sau truy xuất ở `/query` và hai luồng `/chat`. `MVP_OCR_POLICY` mặc định `off`. Chọn `weak` để xử lý ảnh tải lên khi truy xuất còn yếu hoặc câu hỏi cần đọc chữ, và để đọc ảnh nguồn khi câu hỏi yêu cầu. `always` cũng thử OCR trên các truy vấn còn lại có ảnh tải lên. Với ảnh nguồn, API chọn một ảnh SICT đã qua bộ lọc, đọc bản lưu theo `media_key`, rồi giữ số trích dẫn của ảnh khi bổ sung chữ OCR.

API thử ảnh gốc trước. Nếu OCR rỗng hoặc confidence dưới 60/100, API tăng tương phản, phóng ảnh nhỏ và làm nét nhẹ bằng Pillow rồi thử lại một lần. Bản xử lý có tối đa 4 megapixel và 3 MiB. Hai lượt OCR dùng chung ngân sách 18 giây.

Với ảnh tải lên và bằng chứng còn yếu, API tìm lại tối đa một lần bằng chữ OCR đáng tin. Nếu OCR vẫn thiếu, API có thể tìm bằng vector của ảnh đã xử lý. Ảnh tương tự được báo là nguồn liên quan khi chưa có bằng chứng xác nhận hai ảnh cùng nội dung. Kết quả vẫn giữ trường `ocr`; `source_no` trỏ tới ảnh SICT được đọc và `note` giải thích ảnh khó đọc hoặc dịch vụ gặp lỗi. `/chat` phát ghi chú đó một lần. Tính năng đưa chữ OCR vào ngữ cảnh của mô hình trả lời, với VLM mặc định tắt.

## Kiểm chứng

Test offline/mock ở `vercel/tests/ocr.test.mjs` và `tests/test_mvp_ocr_fallback.py` bao gồm success, token, ảnh sai định dạng, quá size, timeout và thứ tự retrieval → OCR → text re-query → answer. Cần chạy thêm trên Vercel thật với ảnh poster tiếng Việt, ảnh banner không chữ, ảnh WebP và trường hợp thiếu traineddata để đo latency, cold start, chất lượng OCR.
