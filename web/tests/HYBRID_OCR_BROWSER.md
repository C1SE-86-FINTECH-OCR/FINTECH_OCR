# Bước 5 · Kiểm thử giao diện Hybrid OCR với Gemini mock

Fixture nạp chính `InvoiceDetailPage.jsx` và `UploadPage.jsx`, cùng API client và panel Vision của ứng dụng. Hóa đơn `DEMO-901`, nhân viên, ảnh PNG và đề xuất đều là dữ liệu tổng hợp. Chọn kịch bản hoặc refresh trang tạo phiên mock mới. Lưu chỉ thay đổi hóa đơn trong bộ nhớ của phiên mock.

## Mở demo trên Windows

Dùng các phụ thuộc Vite/React đã có trong workspace. Bản demo dùng cùng địa chỉ loopback và port frontend 5173 hiện có. Nếu port đang bận, lệnh dừng. Chỉ chạy khi port trống. Từ thư mục gốc dự án:

```powershell
Push-Location web
try {
    node .\node_modules\vite\bin\vite.js --config tests/hybridVision.vite.mjs
} finally {
    Pop-Location
}
```

Mở cửa sổ riêng tư mới tại `http://127.0.0.1:5173/tests/hybridVision.mock.html`. Trang từ chối phiên trình duyệt đã có token ứng dụng. Không đăng nhập. Database, Backend và Gemini Vision thật không cần chạy.

1. Ở kịch bản **Có thể yêu cầu**, mở **Nhật ký API mock**. Danh sách thao tác rỗng cả khi tải lần đầu lẫn sau refresh.
2. Bấm **Yêu cầu Gemini đọc lại**. Hai ô trên dòng 1 cùng xuất hiện với giá trị OCR, đề xuất và bằng chứng. Nhật ký có một mục `proposal` với cả hai ô.
3. Bấm **Dùng đề xuất** dưới tên hàng, rồi **Hủy thay đổi chưa lưu**. Tên quay về giá trị OCR và nhật ký chưa có `save`.
4. Chọn đơn vị rồi bấm **Lưu thay đổi và kiểm tra lại**. Nhật ký có một mục `save` chứa đúng ô đã chọn trong `vision_selection.fields`. Tên hàng, số lượng, tiền và dòng thứ hai giữ nguyên.
5. Mở lại kịch bản **Có thể yêu cầu**, chọn đề xuất rồi bấm **Đổi lần trích xuất**, **Xóa dòng nguồn** hoặc **Khóa hóa đơn mẫu**. Tạo phiên mới trước mỗi thao tác. Đề xuất cũ mất hiệu lực và nút lưu bị vô hiệu hóa.
6. Đổi sang các kịch bản tắt, chưa được phê duyệt, timeout, quota hoặc lỗi kết nối. Hai kịch bản đầu ẩn nút. Ba kịch bản sau báo lỗi khi bấm yêu cầu.
7. Để thử Upload, tải **Tải ảnh tổng hợp** xuống với tên `fixture.png`, rồi vào **Upload mẫu** và chọn đúng ảnh này. Nhật ký có `upload`. Upload không tạo `proposal`.

## Chạy kiểm thử có assertion

Giữ Vite mock đang chạy trong terminal thứ nhất. Trong terminal PowerShell thứ hai, dùng đường dẫn tới `playwright-core/index.mjs` và Chromium đã cài sẵn cho Playwright. Bộ test không tải hay cài chúng.

```powershell
$env:PLAYWRIGHT_CORE_MODULE = (Resolve-Path 'C:\duong-dan\playwright-core\index.mjs').Path
node web/tests/hybridVision.browser.mjs
```

Bộ test khởi động trình duyệt cô lập, kiểm tra luồng thành công trên desktop 1440 px và mobile 390 px, xác nhận số lượt gọi, nội dung PUT và xử lý đề xuất cũ. Kịch bản lỗi dùng phản hồi mock và ngắt kết nối giả lập.

## Xác minh cô lập mạng

Cấu hình Vite mock không nạp `.env`, không có proxy Backend và chỉ mở tài nguyên fixture cùng các route mock được liệt kê. Mọi API ngoài danh sách, kể cả `/api/v1/*`, bị chặn. Chính sách CSP chặn kết nối sai origin. Bộ test trình duyệt còn chặn service worker và chặn request ngoài origin hoặc phạm vi fixture trước khi gửi.

Trong DevTools **Network**, lọc theo `__hybrid_api`. Mọi request nghiệp vụ phải tới `127.0.0.1:5173/__hybrid_api/…`. Kiểm tra header `X-Hybrid-Mock: 1`, nhật ký mock và sự vắng mặt của request tới Backend hoặc Gemini. CSS ứng dụng có khai báo Google Fonts. CSP chặn tài nguyên ngoài origin trong fixture. Khi xong, đóng cửa sổ riêng tư và dừng Vite mock bằng **Ctrl+C**.
