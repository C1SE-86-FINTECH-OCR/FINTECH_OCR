# Tiện ích điền thông tin tra cứu hóa đơn

Trong Chrome hoặc Edge, mở trang quản lý tiện ích, bật chế độ nhà phát triển và chọn **Load unpacked** cho thư mục này.

1. Mở **Tra cứu & xác minh hóa đơn** trong FINTECH OCR. Kiểm tra nền tảng và các trường, rồi chọn **Xác nhận và sao chép cho tiện ích**.
2. Chọn **Mở trang tra cứu**. Mở tiện ích, dán gói dữ liệu rồi chọn **Điền biểu mẫu trên tab này**.
3. Đối chiếu giá trị đã điền. Chọn các mục còn thiếu, tự nhập CAPTCHA và tự bấm tìm kiếm. Ghi nhận kết quả trong FINTECH OCR theo quyền hiện có.

Tiện ích dùng quyền `activeTab` khi người dùng thao tác. Gói dữ liệu đi qua clipboard, không chứa token đăng nhập và không được đưa vào URL, lưu trong tiện ích hay gửi lên máy chủ của tiện ích. Chỉ các trường adapter hỗ trợ mới được đưa vào trang đích. Nếu dữ liệu nhạy cảm, dùng phương án sao chép từng trường theo quy định nội bộ.

Các biểu mẫu được kiểm tra trên HTML công khai gồm ASIA Invoice, MISA meInvoice, FPT tại `fpt.vn/einvoice/vi` và VNPT tại `xemhoadon32.vnpt.vn/Portal/SearchToken`. Địa chỉ Viettel cũ chuyển sang trang giới thiệu trong lần kiểm tra. Cổng Thuế chưa có ánh xạ biểu mẫu được xác minh. Hai nền tảng này dùng mở trang và sao chép thủ công. Nếu trang đổi đường dẫn hoặc biểu mẫu, tiện ích sẽ dừng hoặc chỉ điền trường còn khớp.
