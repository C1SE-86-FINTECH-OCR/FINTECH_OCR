# FINTECH OCR

## Task 3 — Mobile Web Access (không cần Expo Go)

Chạy `npm run mobile:qr` tại thư mục gốc. Hostname HTTPS được ngrok Free cấp sẵn
phục vụ bản build Website và `/api/v1` qua Gateway loopback, cùng origin.
Không trỏ tunnel trực tiếp tới Backend, Vite hoặc PostgreSQL.

### Cấu hình một lần bởi quản trị viên

1. Đăng ký Free tại https://dashboard.ngrok.com/signup, không bật gói trả phí.
2. Cài CLI chính thức theo https://ngrok.com/download/windows; nếu có WinGet:
   `winget install ngrok -s msstore`. Launcher cũng tự tìm executable trong
   `backend/.venv/Scripts`, hoặc dùng đường dẫn riêng ở `MOBILE_NGROK`.
3. Theo **Your Authtoken / Connect** trong dashboard, chạy
   `ngrok config add-authtoken <token>` tại máy. Không gửi token vào Chat/Git.
   Giữ cấu hình người dùng của ngrok ngoài repository.
4. Sao chép `.env.mobile.example` thành `.env.mobile` (Git bỏ qua).
   Điền `MOBILE_PUBLIC_URL` bằng đúng HTTPS dev domain được tài khoản Free cấp,
   không dùng tên miền tùy chọn có tính phí.
5. Đặt `MOBILE_ACCESS_PASSWORD` là mật khẩu ngẫu nhiên ít nhất 24 ký tự,
   khác mật khẩu FINTECH; chỉ chia sẻ riêng với người được phép truy cập.
   Không sửa `.env` Backend/Frontend.

```powershell
npm run mobile:qr -- --check-local
npm run mobile:qr
```

Launcher kiểm tra PostgreSQL/schema chỉ đọc, build với `/api/v1` tương đối,
tái sử dụng Backend hiện có hoặc khởi động tại loopback 8000. Gateway chỉ nghe
127.0.0.1:8787. Chỉ phát QR sau khi HTTPS yêu cầu xác thực truy cập và API từ chối
khách chưa xác thực. Không chạy migration hoặc bỏ qua giới hạn Local Preview.

Trên điện thoại, tắt Wi-Fi, dùng 4G/5G, quét QR bằng camera mặc định. Chọn
**Visit Site** nếu ngrok Free hiển thị cảnh báo, nhập mật khẩu Mobile rồi đăng nhập
FINTECH bằng tài khoản hiện có. Không cần Expo Go hoặc cài ứng dụng.
Gateway dùng cookie Secure/HttpOnly/SameSite. Mặc định phiên kéo dài một giờ;
chọn “Ghi nhớ thiết bị này trong 7 ngày” trên thiết bị riêng để giảm nhập lại.
Phiên còn hiệu lực sau khi khởi động lại launcher với cùng mật khẩu và hostname.
Đổi MOBILE_ACCESS_PASSWORD sẽ thu hồi mọi phiên Mobile đã cấp; không đưa mật khẩu
hoặc token vào QR. Chế độ riêng tư/xóa cookie có thể làm mất ghi nhớ.
Lớp này độc lập JWT/phân quyền FINTECH; không dùng HTTP Basic vì
xung đột header Bearer của API. Giới hạn toàn Gateway là 5 lần nhập/phút.
Khi hết phiên, mở `/__mobile/login` để xác thực lại.
Ngrok Free vẫn có trang Visit Site cho lần mở đầu bằng trình duyệt; sau khi chấp
nhận, ngrok ghi nhớ lựa chọn trong 7 ngày bằng cookie. QR mở URL thông thường
không thể thêm header `ngrok-skip-browser-warning`; Gateway không thể bỏ qua
cảnh báo ở phía ngrok cho lần mở đầu đó. Không nhúng bí mật vào QR để né xác thực.

Ctrl+C chỉ dừng tiến trình do launcher đó tạo ra; giữ Backend có sẵn.
Request inspection của ngrok được tắt; launcher không log nội dung API.
Ngrok vẫn là bên trung chuyển HTTPS: chỉ dùng tài liệu thử được phép khi kiểm tra
Internet. Free có giới hạn băng thông/số request, không phải dịch vụ vô hạn.

### Kiểm thử hồi quy cục bộ

```powershell
cd backend
.venv/Scripts/python.exe -m pytest tests/test_mobile_gateway.py
cd ../web
npm test
npm run test:mobile
npm run test:mobile:pdf
npm run build
```

Fixture kiểm tra SSE, cookie truy cập, JWT, upload, responsive và PDF.js.
Không coi fixture là bằng chứng camera vật lý hoặc kết nối 4G/5G. Chỉ nghiệm thu
sau khi điện thoại thật mở HTTPS, đăng nhập và thao tác thành công qua mạng di động.

Tài liệu chính thức: [cấu hình CLI](https://ngrok.com/docs/gateway/endpoints/agent-cli-quickstart),
[giới hạn Free](https://ngrok.com/docs/pricing-limits/free-plan-limits).

**Internal Expense Invoice Digitization and Extraction System**

Capstone Project 1 (CMU-SE 450) · Team **C1SE.86** · International School, Duy Tan University

## Overview

FINTECH OCR is a web application for managing internal expense invoices. Employees upload PDF, JPG/PNG, or XML invoices; the system extracts draft fields, performs rule-based validation, and supports review, correction, approval, tax lookup, and reporting.

> **Implementation status:** The repository contains a working development baseline, not a verified production release. The chatbot endpoint currently implements role-scoped database queries, **not Gemini/RAG**. OCR extraction is a draft that requires human review. Features described as planned in the project documents should not be assumed complete.

## User Roles

- **Admin:** user administration, oversight, audit and authorized accounting functions.
- **Accountant:** invoice review, approval/rejection, tax lookup, reporting and business-trip management.
- **Employee:** upload, review/correction, submission and permitted invoice/trip views.

## Repository Structure

```text
backend/  FastAPI application, SQLAlchemy models, OCR extraction, migrations and tests
web/      React + Vite frontend, CSS and tests
docs/     Project and contribution notes
```

## Technology

| Area | Current repository |
| --- | --- |
| Frontend | React, Vite, JavaScript, CSS |
| Backend | Python, FastAPI, SQLAlchemy |
| Authentication | JWT and role-based access control |
| OCR | Tesseract via pytesseract; PDF/XML processing |
| Database | SQLite for local development; PostgreSQL is the target DBMS in project design |
| Export | Openpyxl |

The **project specification** additionally targets PostgreSQL + pgvector, Tailwind CSS, Gemini/RAG and cloud storage. These are design targets and must be checked against actual implementation before being described as delivered.

## Local Development

### Backend

1. Install Python and Tesseract OCR.
2. Open a terminal in `backend/`.
3. Create a virtual environment and install dependencies:
   ```bash
   python -m venv .venv
   pip install -r requirements.txt
   ```
4. Copy `.env.example` to `.env`, configure a **unique** `JWT_SECRET`, and select a suitable database.
5. For an **existing** database, stop the API, back up the database, and follow [the migration instructions](backend/migrations/README.md). Run `python -m migrations.upgrade_existing` to check the target and `python -m migrations.upgrade_existing --apply` to apply the additive upgrades. Skip this for a new SQLite development database.
6. Start the API:
   ```bash
   uvicorn app.main:app --reload
   ```
7. Check `http://localhost:8000/health`.

> The example configuration defaults to local SQLite. PostgreSQL setup requires a separately prepared schema/migration process. Do not apply the test-only migration to the main database.

### Frontend

1. Open another terminal in `web/`.
2. Install dependencies and run Vite:
   ```bash
   npm ci
   npm run dev
   ```
3. Open `http://localhost:5173`. Use `web/.env.example` to configure `VITE_API_URL` if needed.

## Tests

From `backend/`:
```bash
pytest
```

From `web/`:
```bash
node --test tests/*.test.js
npm run build
```

These are local test commands; passing results are **not** asserted here.

## Git Workflow

- `main`: stable/release branch.
- `develop`: integration branch and current default branch.
- `feature/<name-or-task>`: individual development branches created from `develop`.
- Open a Pull Request from the feature branch to `develop`; describe actual code changes and tests, request review, and merge only after review.
- Do not push secrets, local databases, uploaded invoice files, or generated build artifacts.

## Project Plan

Project period: **03 September – 15 December 2026**. The **Project Plan v1.2** defines **four development sprints**. Sprint dates should be taken from the approved Project Plan when other documents differ.

## Team

| Name | Role |
| --- | --- |
| Tran Phuoc Nhan | Scrum Master / Project Leader |
| Tran Phuoc Hiep | Team Member |
| Tran Quang Thien | Team Member |
| Tran Quoc Huy | Team Member |

**Mentor:** MSc. Dang Ngoc Trung

## Scope

The project focuses on Vietnamese expense invoices and evaluation with simulated data. Invoice extraction and validation support human review; legal authenticity certification and payment gateway integration are not claimed as delivered features.
