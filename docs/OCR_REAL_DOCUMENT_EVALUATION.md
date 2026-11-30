# Đánh giá OCR trên hóa đơn thực tế mới

> Tài liệu công cụ đánh giá lịch sử. Source evaluator hiện được lưu tại `research/ocr_development/current/backend/tools/evaluate_ocr_dataset.py`; các đường dẫn `backend/tools/evaluate_ocr_dataset.py` bên dưới mô tả vị trí khi tài liệu được viết. Evaluator này đo các hàm parser trực tiếp, không thay thế phép đo pipeline Task 4 tại `backend/tests/task42_baseline.py` và `backend/tests/task49_evaluation.py`. Không dùng kết quả lịch sử làm nghiệm thu phiên bản hiện tại; không đưa chứng từ riêng tư vào Git.

## Mục đích và nguyên tắc

`backend/tools/evaluate_ocr_dataset.py` đo baseline parser hiện tại mà không gửi file ra ngoài máy, gọi API, mở PostgreSQL hoặc sửa code OCR. Công cụ dùng `text_from_file`, `extract_fields` và `extract_line_items` đang được API upload sử dụng.

Tách manifest tài liệu (`documents.csv`) khỏi đáp án (`labels.jsonl`). Công cụ chạy OCR trên toàn bộ file trước, sau đó mới đọc đáp án. Không sửa parser dựa trên tập `held_out`. Nếu dùng đáp án held-out để cải tiến, tập đó trở thành development; lần nghiệm thu cần tập held-out mới.

Không dùng dữ liệu trong `backend/tests/fixtures`, `backend/uploads` hoặc dữ liệu seed làm tập đánh giá độc lập. Chỉ đưa hóa đơn thực tế vào khi người cung cấp có quyền sử dụng và lưu cục bộ an toàn.

## Cấu trúc dữ liệu

Tạo thư mục riêng bên ngoài repository, ví dụ `D:\FINTECH_OCR_OCR_Eval`:

```text
D:\FINTECH_OCR_OCR_Eval\
  documents.csv
  labels.jsonl
  documents\
    INV-001.jpg
    INV-002.pdf
```

`documents.csv` không chứa trường chuẩn hoặc câu trả lời:

```csv
document_id,file,split,category,layout_family
INV-001,documents/INV-001.jpg,held_out,restaurant,thermal-new
INV-002,documents/INV-002.pdf,development,supermarket,table-layout-b
```

- `split`: chỉ nhận `development` hoặc `held_out`.
- `category`: phân nhóm báo cáo, ví dụ `einvoice`, `retail_bill`, `restaurant`, `supermarket`, `hotel`, `office_supplies`, `services`, `other`.
- `layout_family`: tên nhóm bố cục do người đánh nhãn đặt; không dùng làm đầu vào parser.
- ID phải duy nhất; file PNG/JPG/JPEG/PDF tối đa 20 MB; file phải nằm bên trong thư mục dataset.

Nhãn có thể ở dạng JSONL (một JSON object mỗi ID) hoặc JSON (mảng object) và được truyền bằng `--labels-file`. Người có chuyên môn xác minh toàn bộ thông tin nhìn thấy; giá trị không có/không đọc được là `null`, không bỏ key. Mỗi `expected` có các key `document_type`, `seller_name`, `invoice_date`, `seller_tax_code`, `invoice_number`, `items`, `subtotal`, `vat_amount`, `total_amount`. Ngày dùng ISO `YYYY-MM-DD`; số tiền và số lượng dùng số, không có dấu phân cách:

```json
{"document_id":"INV-001","review_status":"approved","expected":{"document_type":"bill","seller_name":"Tên người bán","invoice_date":"2026-11-17","seller_tax_code":null,"invoice_number":"RC-001","items":[{"description":"Tên mặt hàng","quantity":2,"unit_price":10000,"amount":20000}],"subtotal":null,"vat_amount":null,"total_amount":20000}}
```

`review_status: "approved"` được tính vào metric chính thức; `partial` chỉ chấm các tên trường trong `verified_fields` (dùng `items.0.amount` cho dòng item đầu tiên); `excluded` bị loại khỏi metric và cần `review_notes`. Các trạng thái chưa được duyệt như `needs_user_confirmation` bị evaluator từ chối. Báo cáo tách riêng metric chính thức, metric trường đã xác minh một phần, và tài liệu bị loại; trường không có trong danh sách xác minh không được tính đúng hoặc sai.

Mỗi item phải có đủ `description`, `quantity`, `unit_price`, `amount`; trường không in trên bill được ghi `null`. Xác minh riêng số lượng × đơn giá, giảm giá/phụ phí và tổng cuối trên chứng từ trước khi chốt nhãn.

## Chạy baseline trên Windows PowerShell

Đảm bảo `.venv` backend đã có dependencies hiện tại và Tesseract cùng `vie`/`eng` đang cài. Lệnh dưới chỉ đọc dataset và ghi kết quả vào thư mục output ngoài repo:

```powershell
Set-Location 'D:\C1SE.86_FINTECH OCR\FINTECH_OCR_GitHub\backend'
$dataset = 'D:\FINTECH_OCR_OCR_Eval'
$output = 'D:\FINTECH_OCR_OCR_Eval_Results\baseline_2026-11-17'
.\.venv\Scripts\python.exe tools\evaluate_ocr_dataset.py --dataset-dir $dataset --output-dir $output
```

Nếu không muốn thêm manifest vào thư mục hóa đơn, đặt CSV ở một vị trí riêng rồi truyền `--manifest-file D:\path\documents.csv`; nội dung cột `file` vẫn phải trỏ tới file nằm dưới `dataset-dir`.

Có thể giữ đáp án chuẩn ngoài thư mục ảnh và truyền `--labels-file D:\path\labels.jsonl`. Công cụ chỉ mở file nhãn sau khi đã hoàn thành OCR mọi tài liệu.

Output gồm:

- `predictions.json`: dự đoán OCR/extraction, method, checksum file và các trường kết quả.
- `report.json`: metadata, checksum source parser, phiên bản Tesseract, số file và độ chính xác theo split/category/layout khi labels có sẵn.
- `per_document.csv`: từng trường dự đoán/chuẩn và exact/normalized match.

Normalized match bỏ khác biệt dấu tiếng Việt cho tên/mô tả nhưng giữ cột exact riêng. Ngày và số được chuẩn hóa định dạng; MST bỏ ký tự phân cách. Accuracy item được tính theo thứ tự dòng và có metric riêng cho số lượng, đơn giá, thành tiền, mô tả và số dòng. Metric `all_fields_normalized_correct` chỉ PASS khi toàn bộ trường đã khai báo (kể cả null) và mọi dòng khớp.

Nếu chạy khi chưa có `labels.jsonl`, công cụ chỉ tạo predictions và đánh `awaiting_labels`; không sinh accuracy. Labels phải bao phủ đúng toàn bộ document IDs trong manifest.

## Thiết kế tập đo

- Bắt đầu bằng 30–50 hóa đơn thực tế mới; phân tầng nhiều loại/ngành/bố cục, gồm bill không MST, nhà hàng, siêu thị, khách sạn, văn phòng phẩm, dịch vụ và e-invoice nếu có.
- Giữ tối thiểu một tập held-out không dùng để chỉnh parser. Ghi lại cửa hàng/bố cục mới, chất lượng ảnh, số trang, orientation và trường thực sự hiện diện.
- Đáp án chuẩn được người xác minh độc lập, đặc biệt các khoản subtotal, VAT, discount, phụ phí, tổng thanh toán, tiền khách đưa và tiền thối.
- Báo cáo theo từng trường, từng hóa đơn, nhóm ngành/bố cục và số hóa đơn khớp toàn bộ. Không suy ra độ chính xác tổng quát từ unit tests hoặc một invoice.
- Trước khi sửa parser theo lỗi baseline, lưu output, source hash và nhãn. Sau sửa chỉ đo lại trên development; dùng một held-out mới để nghiệm thu.

## Quy trình end-to-end trên môi trường test

Đánh giá offline không ghi DB. Chỉ chạy Web E2E riêng sau khi có môi trường test được xác minh và backup phù hợp:

1. Tạo/xác minh backup PostgreSQL **test**; không restore, migrate, seed hoặc ghi DB chính.
2. Xác minh process Backend runtime (không chỉ `.env` hoặc `/health`): `APP_ENV=testing`, `current_database()=fintech_ocr_rbac_test`, upload directory là `uploads_rbac_test`.
3. Xác minh Vite gọi đúng Backend test và đăng nhập bằng tài khoản Employee test.
4. Dùng bản sao của held-out docs và tải qua giao diện Web. Lưu invoice ID, response, screenshot/trace và source SHA-256.
5. Đọc lại DB test: invoice fields, `extraction_runs.raw_text/extracted_json`, `invoice_items`, validation results, source checksum và bytes ở upload test.
6. Mở lại chi tiết hóa đơn trên Web sau reload, xác minh trường và line items so với nhãn chuẩn; chỉ sửa bằng Review/Edit nếu đó là một bước riêng sau phép đo baseline.
7. Không đánh giá OCR bằng hóa đơn đã chỉnh tay. Giữ baseline OCR trước correction tách biệt với kết quả sau người dùng sửa.

Trạng thái hiện tại chưa thực hiện bước Browser/PostgreSQL này.



## Dataset integrity note - 2026-11-18

The HD-01 through HD-07 set has now been reviewed and used to frame OCR improvement work. Do not reuse it as an untouched held-out acceptance set or tune rules/configuration from any post-change score. Prepare a new independent held-out set; development documents must be split before parser changes.
