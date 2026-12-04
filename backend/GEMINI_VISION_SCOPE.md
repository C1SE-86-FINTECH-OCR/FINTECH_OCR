# Gemini Vision theo phạm vi quản trị

## Cấu hình trực tiếp cho môi trường Upload có phạm vi kiểm soát

Đặt `GEMINI_VISION_AUTHORIZED_UPLOADS_ONLY=true` chỉ khi người vận hành bảo đảm môi trường
này chỉ tiếp nhận chứng từ không nhạy cảm mà mình có quyền gửi tới Google theo điều khoản Free Tier.
Cờ này là xác nhận ở cấp môi trường. Ứng dụng không tự xác định quyền chia sẻ hoặc độ nhạy cảm của từng tệp.

Giữ `GEMINI_ENABLED=false`, `GEMINI_VISION_ENABLED=true`, `GEMINI_FREE_TIER_CONFIRMED=true`,
`GEMINI_BILLING_DISABLED_CONFIRMED=true`, `GEMINI_DATA_PROCESSING_APPROVED=true`,
`GEMINI_PAID_TIER_CONFIRMED=false`, API key, quota và model hiện có. Bật riêng
`GEMINI_VISION_ALLOW_IMAGE_TRANSFER` hoặc `GEMINI_VISION_ALLOW_PDF_TRANSFER` theo phạm vi được phép.
`GEMINI_VISION_ALLOW_XML_REVIEW` chỉ cho phép gửi mã kiểm tra XML khi cần.
Đặt `GEMINI_POLICY_AUDIT_DIR` ngoài Git, có quyền ghi. Sau khi đổi cấu hình, khởi động lại Backend.

Luồng này không cần các biến `GEMINI_VISION_SYSTEM_POLICY_ENABLED`, `GEMINI_VISION_SHARING_MODE`,
`GEMINI_AUTO_POLICY_ENABLED`, `GEMINI_AUTO_POLICY_MODE`, `GEMINI_AUTO_POLICY_PATH`,
`GEMINI_VISION_MANIFEST`, `GEMINI_APPROVAL_REFERENCE` hoặc `GEMINI_FREE_TIER_REFERENCE`.
Chỉ xóa các biến cũ nếu chúng không còn được module khác sử dụng.

## Chế độ chia sẻ do quản trị viên cấu hình

Backend PostgreSQL dùng `GEMINI_VISION_SHARING_MODE=admin_approval` và
`GEMINI_VISION_SYSTEM_POLICY_ENABLED=true` cho Upload tự động và nút Thử lại AI.
Giữ `GEMINI_ENABLED=false`. Cấu hình Vision, project Free Tier, xác nhận billing tắt
và thư mục audit ngoài Git theo `.env.example`.

Để tương thích cấu hình cũ, khi cả `GEMINI_VISION_SYSTEM_POLICY_ENABLED` và
`GEMINI_AUTO_POLICY_ENABLED` đều bật và `GEMINI_AUTO_POLICY_MODE=approved_scope`,
policy quản trị được ưu tiên kể cả khi cấu hình cũ còn ghi `user_attestation`.
Nếu policy không đọc được hoặc tài liệu ngoài phạm vi, Backend giữ kết quả cục bộ.

Backend kiểm tra quyền của nhân viên và chính sách quản trị cho đúng tệp trước khi gửi.
Audit ghi căn cứ cấp quyền của hệ thống và phạm vi chia sẻ. Luồng này không ghi nhận lời xác nhận thay nhân viên.

Sau khi được phép thử thật, Upload một chứng từ tổng hợp thuộc phạm vi đã duyệt. Kiểm tra đề xuất, audit và bản nháp trước khi bấm Lưu.

## Chế độ phê duyệt của quản trị viên

Chế độ mặc định `GEMINI_VISION_SHARING_MODE=admin_approval` giữ các lựa chọn bên dưới.

Upload luôn xử lý cục bộ trước. Sau đó Backend tự động gọi Vision khi chính sách hệ thống cho phép đúng định dạng, loại chứng từ và người tải. Chế độ `user_attestation` không chạy tự động vì giao diện đã bỏ bước xác nhận theo từng tệp. Đề xuất chỉ vào bản nháp khi nhân viên chọn và chỉ được ghi khi bấm Lưu.

Dùng Backend PostgreSQL và cấu hình Vision Free Tier đã phê duyệt trong `.env.example`. Giữ `GEMINI_ENABLED=false`. Bật `GEMINI_VISION_ENABLED` và `GEMINI_VISION_ALLOW_IMAGE_TRANSFER` sau khi xác nhận project, billing đã tắt, Free Tier và quyền xử lý dữ liệu. Cung cấp key qua kênh bí mật cùng các mã tham chiếu phê duyệt. Đặt thêm:

```dotenv
GEMINI_AUTO_POLICY_ENABLED=true
GEMINI_AUTO_POLICY_MODE=approved_scope
GEMINI_AUTO_POLICY_PATH=C:/FINTECH-OCR-private/employee_upload_scope.json
GEMINI_POLICY_AUDIT_DIR=C:/FINTECH-OCR-private/vision_audit
```

Đặt policy ngoài Git, chỉ quản trị viên có quyền sửa. Cấp quyền ghi thư mục audit cho tiến trình Backend. Mẫu dưới đây cần thay ID và tham chiếu bằng các phê duyệt thực tế:

```json
{
  "enabled": true,
  "scope_id": "organization-non-sensitive-receipts",
  "scope_basis": "administrator_authorized_uploads",
  "description": "Ảnh bill không nhạy cảm trong phạm vi tổ chức có quyền chia sẻ",
  "user_ids": [],
  "file_types": ["jpg", "png"],
  "data_class": "authorized_invoice",
  "external_transfer_approved": true,
  "sharing_authority_confirmed": true,
  "free_tier_terms_accepted": true,
  "sensitivity": "non_sensitive",
  "approval_reference": "<ma-phe-duyet-thuc-te>",
  "image_transfer_approved": true,
  "vision_document_types": ["bill"],
  "vision_employee_access": "all"
}
```

Hai trường `image_transfer_approved` và `vision_document_types` cấp quyền riêng cho Vision. `vision_employee_access: "all"` dùng quyền nhân viên và quyền sửa hóa đơn hiện có, kể cả với tài khoản mới. `user_ids: []` giữ danh sách quyền gửi văn bản rỗng. Policy gửi văn bản cũ không tự cấp quyền gửi ảnh. Phiên OCR Upload vẫn chạy cục bộ khi bật cờ `GEMINI_AUTO_POLICY_ENABLED`.

Quản trị viên phải xác nhận tổ chức có quyền chia sẻ toàn bộ ảnh thuộc phạm vi và ảnh không nhạy cảm. Việc chọn loại chứng từ chỉ giới hạn loại mà OCR đã phân loại. Nếu quyền chia sẻ không áp dụng cho mọi ảnh trong nhóm đó, dùng `scope_basis: "authorized_source_documents"` và `authorized_source_roots` trỏ tới thư mục nguồn được duyệt ngoài Git và ngoài kho Upload. Backend chỉ chấp nhận khi tìm được đúng bytes của ảnh trong thư mục nguồn. Cả hai cách đều không cần danh sách từng nhân viên hay hash nhập tay.

Ở chế độ phạm vi, không cần thêm SHA-256 thủ công vào manifest. Backend vẫn tính hash, kiểm tra khớp file lưu và ghi quyết định theo đúng ảnh, tài khoản, hóa đơn, loại chứng từ và mã phê duyệt trước khi gửi. Policy được đọc lại trước dispatch. Nếu policy bị thu hồi hoặc audit không ghi được thì dừng. Chế độ `manifest` vẫn dùng `GEMINI_VISION_MANIFEST` cho phê duyệt từng ảnh.

Vision tự chạy sau khi Upload đã lưu kết quả cục bộ nếu `GEMINI_VISION_SYSTEM_POLICY_ENABLED=true`,
`GEMINI_VISION_SHARING_MODE=admin_approval` và chứng từ đáp ứng chính sách quản trị đang áp dụng.
Quản trị viên cần cấu hình `GEMINI_AUTO_POLICY_ENABLED=true`, `GEMINI_AUTO_POLICY_MODE=approved_scope`
và policy có phạm vi người dùng, loại chứng từ, định dạng, quyền chia sẻ và dữ liệu không nhạy cảm.
JPG/JPEG/PNG giữ giới hạn 4 MiB và 16 MP. Google nhận ảnh gốc và các giá trị OCR dùng để đối chiếu.

PDF và XML vẫn xử lý cục bộ theo mặc định. Để bật các tùy chọn dưới đây, thêm định dạng tương ứng vào policy `approved_scope`:

- `GEMINI_VISION_ALLOW_PDF_TRANSFER=true` cho phép gửi nguyên PDF cùng các giá trị OCR dùng để đối chiếu. PDF phải đọc được, không khóa mật khẩu, tối đa 4 MiB và 50 trang. Backend chỉ chấp nhận đề xuất nếu Gemini khai báo đủ số trang và gắn từng giá trị với một trang hợp lệ.
- `GEMINI_VISION_ALLOW_XML_REVIEW=true` chỉ cho phép gửi danh sách mã kiểm tra đã định nghĩa khi XML đọc được và có vấn đề. XML gốc, chữ ký, số liệu và thông tin các bên giữ cục bộ. Gemini không đề xuất sửa giá trị XML. Kiểm tra cục bộ dựa trên cấu trúc hóa đơn và các trường đã phân tích. Nếu có chữ ký, giao diện báo trạng thái chưa xác minh.

Màn chi tiết hiển thị báo cáo và cho phép chọn đề xuất ảnh/PDF vào bản nháp để người dùng tự lưu.

## Quota dùng chung

Để bật model dự phòng cho Upload, đặt `GEMINI_VISION_MODEL=gemini-3.1-flash-lite` và
`GEMINI_VISION_FALLBACK_MODEL=gemini-3.5-flash-lite`. Đặt cả
`GEMINI_VISION_FALLBACK_REQUESTS_PER_MINUTE` và `GEMINI_VISION_FALLBACK_REQUESTS_PER_DAY`
lớn hơn 0, theo quota Free Tier của model dự phòng trong Google AI Studio, rồi khởi động lại Backend.
Model dự phòng dùng cùng project, API key, quyền gửi ảnh và ledger. Nó chỉ chạy sau khi model chính
trả 503 hoặc timeout ở lượt đầu và lượt thử lại. HTTP 400 dừng ngay. HTTP 429 giữ cooldown
chung của project và không chuyển model vì ứng dụng chưa xác minh được quota độc lập trực tiếp từ Google.

Đặt `GEMINI_REQUESTS_PER_MINUTE` và `GEMINI_REQUESTS_PER_DAY` không cao hơn RPM và RPD Free Tier của đúng project và model trong Google AI Studio. Giá trị 5 và 20 trong cấu hình mẫu là ngân sách mặc định của ứng dụng. Dùng riêng một project cho Vision với `GEMINI_ENABLED=false` để các worker chia sẻ ngân sách qua PostgreSQL. Nếu có ứng dụng khác dùng chung project, chừa ngân sách cho phần sử dụng đó. PostgreSQL đếm theo cửa sổ trượt một phút và 24 giờ. Google áp dụng các hạn mức riêng của project, bao gồm hạn mức token.

`GEMINI_VISION_QUEUE_WAIT_SECONDS` (mặc định 3, từ 0 đến 10) chỉ cho phép chờ ngắn khi project đang bận. Mỗi worker có tối đa bốn yêu cầu chờ và mỗi project chỉ gửi một lượt Vision tại một thời điểm. Upload có thể thử lại một lần sau HTTP 503, timeout hoặc 429 với cooldown không quá 3 giây. Mỗi lần gửi cần reservation riêng và kiểm tra lại quyền, revision và quota. Cooldown dùng chung theo `GEMINI_RATE_LIMIT_COOLDOWN_SECONDS` hoặc `Retry-After` của Google nếu dài hơn. Khi cooldown dài hơn hoặc hết quota, nhân viên tiếp tục kiểm tra bằng kết quả OCR cục bộ.
