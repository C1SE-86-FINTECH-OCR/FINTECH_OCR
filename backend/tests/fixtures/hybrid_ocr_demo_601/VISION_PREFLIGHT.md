# DEMO-601 · Chuẩn bị một lượt Gemini Vision

Phê duyệt `DEMO-601-OPERATOR-APPROVAL-2026-12-02` áp dụng cho đúng byte của `demo_601_ambiguous.png` để thử một lần cho `items[1].description`. Bản ảnh rõ, ảnh LAN DUY LINH và mọi ảnh khác nằm ngoài phạm vi. Backend áp dụng manifest theo SHA-256 của toàn bộ ảnh. Giới hạn một lần và một ô là điều kiện của lượt thử, không phải trường trong schema manifest.

## Xác minh file đã được duyệt

Từ thư mục gốc dự án, chạy PowerShell ở chế độ chỉ đọc.

```powershell
$fixture = '.\backend\tests\fixtures\hybrid_ocr_demo_601'
$manifestPath = (Resolve-Path (Join-Path $fixture 'vision_manifest.json')).Path
$approval = (Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json).documents
$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $fixture 'demo_601_ambiguous.png')).Hash
if (@($approval).Count -ne 1 -or $approval[0].sha256 -ine $hash) {
    throw 'DEMO-601 SHA-256 mismatch. Stop before uploading or requesting Vision.'
}
```

Nếu ảnh được tạo lại và hash đổi, dừng để phê duyệt file mới. Giữ nguyên hash đã duyệt trong manifest này.

## Điều kiện cho môi trường thử riêng

### Tạo PostgreSQL dành riêng cho DEMO-601

Từ thư mục gốc dự án trong PowerShell 7.2 trở lên, dùng Docker CLI với context Docker Desktop cục bộ. Script gọi `psql` trong container `fintech_hybrid_test_pg` bằng `docker exec -i`. Windows không cần cài `psql`. Container test phải đang chạy, publish đúng `127.0.0.1:55432` và dùng volume `fintech_hybrid_test_data`. Script chỉ đọc thông tin mount của container chính để kiểm tra hai bên tách biệt. Nhập tài khoản quản trị của instance **test**, rồi thu kết quả vào biến. Không bật PowerShell tracing hoặc in toàn bộ biến kết quả.

```powershell
$testAdmin = Read-Host 'Role quan tri PostgreSQL test'
$adminSecret = Read-Host 'Mat khau quan tri PostgreSQL test' -AsSecureString
try {
    $demo601 = & .\backend\tests\fixtures\hybrid_ocr_demo_601\New-Demo601Postgres.ps1 `
        -TestAdmin $testAdmin -TestAdminPassword $adminSecret
} finally {
    Remove-Variable adminSecret
}
$demo601 | Select-Object Verified, Container, Host, Port, Database, Role, Marker, EmptySchema
```

Chỉ coi bước này thành công khi `Verified` và `EmptySchema` đều là `True`. Mật khẩu role sinh ngẫu nhiên được giữ trong `$demo601.RunnerPassword` dưới dạng `SecureString` của phiên PowerShell hiện tại. Giữ phiên này cho bước bootstrap sau. Script truyền mật khẩu đăng nhập qua stdin của Docker để shell bên trong container cấp cho `psql` trong bộ nhớ. SQL tạo role chỉ chứa SCRAM verifier. Script kiểm tra lại database bằng role mới và giữ đầu ra lỗi từ Docker hoặc `psql` ngoài Terminal.

Nếu script dừng sau khi bắt đầu provisioning, thông báo ghi tên database và role để người vận hành kiểm tra. Không chạy lại ngay vì một phần tài nguyên có thể đã được tạo. Script không tự dọn tài nguyên và không tạo bảng ứng dụng hoặc tài khoản nhân viên.

### Tạo schema và tài khoản employee

Giữ phiên PowerShell 7.2+ đang có `$demo601` và kích hoạt môi trường Python của Backend. Nhập mật khẩu mới dành riêng cho employee mẫu, ít nhất 12 ký tự và khác mật khẩu role PostgreSQL. Không bật tracing hoặc in biến chứa mật khẩu.

```powershell
$employeeSecret = Read-Host 'Mat khau rieng cho DEMO-601 employee' -AsSecureString
try {
    $demo601Bootstrap = & .\backend\tests\fixtures\hybrid_ocr_demo_601\Initialize-Demo601Postgres.ps1 `
        -Demo601 $demo601 -EmployeePassword $employeeSecret
} finally {
    Remove-Variable employeeSecret
}
$demo601Bootstrap
```

Chỉ tiếp tục khi báo cáo có `Status=verified`, database và role khớp `$demo601`, và `EmployeeEmail=demo601@example.com`. Giữ `UploadDir` để dùng làm `UPLOAD_DIR` của tiến trình thử. Thư mục được tạo mới dưới thư mục tạm của Windows, với tên chứa nonce và nằm ngoài repo.

Wrapper chuyển hai mật khẩu qua stdin của Python. Bootstrap xác minh lại đích PostgreSQL và dùng cùng kết nối cho kiểm tra database rỗng, `Base.metadata.create_all()` và tạo đúng một employee bằng hàm băm của Backend. Nếu có lỗi, transaction SQL được rollback và script dừng. Thư mục tạm có thể còn nếu đã được tạo trước khi lỗi. Kiểm tra trạng thái trước khi chạy lại. Không có bước xóa tự động, seed hoặc migration.

### Kiểm tra trước lượt Vision

Khởi động Backend thử từ phiên PowerShell 7 vẫn có `$demo601` và `$demo601Bootstrap`. Launcher giữ console ở foreground. Lần đầu dùng chế độ mặc định, Vision tắt.

```powershell
& .\backend\tests\fixtures\hybrid_ocr_demo_601\Start-Demo601Backend.ps1 -Demo601 $demo601 -Bootstrap $demo601Bootstrap
```

Trong PowerShell khác, kiểm tra health và danh tính PostgreSQL của tiến trình đang chạy. Endpoint danh tính chỉ đọc database thử và không trả thông tin xác thực.

```powershell
Invoke-RestMethod 'http://127.0.0.1:8000/health'; Invoke-RestMethod 'http://127.0.0.1:8000/__demo601/identity'
```

Phải thấy `status=ok`, `mode=testing`, `verified=true`, database, role và marker đúng DEMO-601, cùng `vision_enabled=false`. Khi xác nhận đủ quyền gửi ảnh, billing tắt, Free Tier và quota còn đủ, dừng Backend thử bằng Ctrl+C. Khởi động lại từ cùng phiên với tham số sau. Launcher yêu cầu nhập `DEMO-601` để xác nhận rồi hỏi API key qua SecureString. Sau khi khởi động, chạy lại lệnh kiểm tra danh tính và xác nhận `vision_enabled=true` trước khi thực hiện bước Upload thủ công.

```powershell
& .\backend\tests\fixtures\hybrid_ocr_demo_601\Start-Demo601Backend.ps1 -Demo601 $demo601 -Bootstrap $demo601Bootstrap -EnableVision
```

Launcher giới hạn một worker tại `127.0.0.1:8000`, không reload và từ chối nếu port đang bận. Cấu hình chỉ có hiệu lực trong tiến trình con. `GEMINI_ENABLED` luôn tắt và quota Vision được đặt một lượt/phút, một lượt/24 giờ. Tra cứu thuế bên ngoài từ Upload được tắt riêng trong tiến trình thử. Launcher không tự Upload ảnh hoặc gọi Vision.

- Chuẩn bị PostgreSQL riêng với database, role và thư mục Upload chỉ dành cho thử nghiệm. Xác minh `DATABASE_URL` và `UPLOAD_DIR` của tiến trình thử trước khi khởi động. Database và thư mục Upload của ứng dụng nằm ngoài phạm vi lượt thử.
- Qua AI Studio, xác nhận key thuộc project thử riêng, model `gemini-3.1-flash-lite` dùng được ở Free Tier, billing tắt và còn quota RPM, RPD, TPM cho một lượt. Người vận hành cần xác nhận chính sách xử lý dữ liệu áp dụng cho project.
- Khi người vận hành quyết định thử, cấu hình riêng tiến trình thử với `GEMINI_VISION_MANIFEST` trỏ tới đường dẫn tuyệt đối của manifest này. `GEMINI_ENABLED=false` và `GEMINI_PAID_TIER_CONFIRMED=false`. Chỉ xác nhận `GEMINI_FREE_TIER_CONFIRMED`, `GEMINI_BILLING_DISABLED_CONFIRMED`, `GEMINI_DATA_PROCESSING_APPROVED` và cấp hai tham chiếu `GEMINI_FREE_TIER_REFERENCE`, `GEMINI_APPROVAL_REFERENCE` sau khi đã kiểm tra. Giữ key trong kênh cấu hình bí mật của tiến trình thử.
- Giữ Vision tắt trong bước chuẩn bị. Sau khi đủ điều kiện và được phép thử, tiến trình thử cần bật riêng cả `GEMINI_VISION_ENABLED` và `GEMINI_VISION_ALLOW_IMAGE_TRANSFER`. Đặt giới hạn thử `GEMINI_REQUESTS_PER_MINUTE=1` và `GEMINI_REQUESTS_PER_DAY=1`. Xác nhận API chi tiết trả `available`, bản trích xuất hiện hành và đúng một target `items[1].description` trước khi bấm một lần. Nếu UI chọn thêm ô hoặc trạng thái khác `available`, dừng.
- Chỉ xem proposal và đối chiếu với ảnh. Dừng sau lượt đầu, kể cả khi gặp 429, timeout hoặc chưa xác nhận được kết quả gửi. Không áp dụng hoặc lưu đề xuất vào hóa đơn.
