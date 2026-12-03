# Kiểm tra tích hợp Hybrid OCR trên Windows

Bộ test dùng PostgreSQL thật dành riêng cho kiểm thử và Gemini Vision mock. FastAPI TestClient gọi ứng dụng trong tiến trình pytest, không chạy Uvicorn, Vite hay lifespan. Mỗi ca tạo schema riêng trong database rỗng bằng model SQLAlchemy rồi xóa đúng schema đó và xác minh đã dọn xong. Bộ test không chạy migration.

## Chuẩn bị database riêng

Dùng một PostgreSQL thử nghiệm đã chạy sẵn trên loopback. Ưu tiên instance dành riêng cho kiểm thử, dùng database bảo trì `postgres` của instance đó. Không lấy DSN hoặc tài khoản từ `.env`. Không dùng database ứng dụng, bản sao chứa hóa đơn thật, tài khoản quản trị làm role của pytest, hoặc database từng dùng cho ca khác còn sót dữ liệu. Máy chạy nên chặn kết nối ra Internet.

Có thể dùng container thử nghiệm `fintech_hybrid_test_pg` nếu máy đã có sẵn. Pytest xác minh DSN và database qua kết nối PostgreSQL. Tên container không phải điều kiện của bộ test.

Trong PowerShell, từ thư mục gốc dự án, nhập port **đang có** của PostgreSQL thử nghiệm và tài khoản quản trị của instance đó. `psql` có thể hỏi mật khẩu quản trị tương tác.

```powershell
$testPort = [int](Read-Host 'Port PostgreSQL thu nghiem dang chay')
$testAdmin = Read-Host 'Role quan tri cua PostgreSQL thu nghiem'
$testNonce = ([guid]::NewGuid().ToString('N')).Substring(0, 24)
$testDb = "fintech_hybrid_$testNonce"
$testRole = "hybrid_runner_$testNonce"
$testMarker = "FINTECH-HYBRID-TEST:$testNonce"
$psqlArgs = @('-X', '-h', '127.0.0.1', '-p', "$testPort", '-U', $testAdmin,
    '-d', 'postgres', '-v', 'ON_ERROR_STOP=1',
    '-v', "test_db=$testDb", '-v', "test_role=$testRole", '-v', "test_marker=$testMarker")

@'
CREATE ROLE :"test_role" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
CREATE DATABASE :"test_db" OWNER :"test_role" TEMPLATE template0;
REVOKE CONNECT ON DATABASE :"test_db" FROM PUBLIC;
COMMENT ON DATABASE :"test_db" IS :'test_marker';
'@ | & psql @psqlArgs
if ($LASTEXITCODE -ne 0) { throw 'Database setup failed. Stop before running pytest.' }

# Đặt mật khẩu riêng cho role dùng một lần trong lời nhắc của psql.
& psql @psqlArgs -c "\password $testRole"
if ($LASTEXITCODE -ne 0) { throw 'Password setup failed. Stop before running pytest.' }
```

Pytest từ chối DSN nếu host, tên database, role hoặc nonce không khớp, hoặc tên database trùng với cấu hình ứng dụng. Mỗi kết nối kiểm tra database, role, quyền sở hữu, quyền quản trị và marker trực tiếp trên PostgreSQL. Trước khi ghi dữ liệu, test cũng từ chối database đã có schema riêng hoặc bảng/hàm trong `public`. Nếu cả hai biến kiểm thử chưa được thiết lập, pytest báo skip.

## Chạy đúng file test

```powershell
$env:FINTECH_HYBRID_TEST_NONCE = $testNonce
$testSecret = Read-Host 'Mat khau role thu nghiem vua dat' -AsSecureString
$testPassword = [uri]::EscapeDataString([Net.NetworkCredential]::new('', $testSecret).Password)
$env:FINTECH_HYBRID_TEST_DSN = "postgresql+psycopg://${testRole}:${testPassword}@127.0.0.1:${testPort}/${testDb}"
Remove-Variable testSecret, testPassword
Push-Location backend
try {
    python -m pytest tests/test_hybrid_ocr_postgres.py -vv
    $hybridTestExit = $LASTEXITCODE
} finally {
    Pop-Location
    Remove-Item Env:FINTECH_HYBRID_TEST_DSN, Env:FINTECH_HYBRID_TEST_NONCE
}
if ($hybridTestExit -ne 0) { Write-Warning 'Integration test failed. Do not enable live Vision.' }
```

Chạy file này riêng, không gom cả thư mục test và không chạy song song qua pytest-xdist. Hai request đồng thời được tạo bên trong ca test. Test kiểm tra PID PostgreSQL riêng và xác nhận session thứ hai thực sự chờ khóa. Test cooldown tạo lại bộ giới hạn trong bộ nhớ để mô phỏng worker khác, rồi xác nhận PostgreSQL quyết định chặn. Test quota thay đổi thời điểm ghi trong schema thử nghiệm để kiểm tra hai cửa sổ thời gian mà không cần chờ.

## Xác minh và dọn dẹp

Fixture xác minh schema đã biến mất sau mỗi ca. Sau khi pytest thoát, truy vấn sau phải trả về `false`. Nếu là `true`, kiểm tra vì sao pytest bị ngắt hoặc teardown thất bại trước khi chạy lại.

```powershell
$testDbArgs = @('-X', '-h', '127.0.0.1', '-p', "$testPort", '-U', $testAdmin, '-d', $testDb,
    '-v', 'ON_ERROR_STOP=1')
& psql @testDbArgs -c "SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname LIKE 'hybrid_case_%') AS schemas_remaining"
```

Để xóa cả database và role dùng một lần, chỉ chạy đoạn sau trên instance thử nghiệm đã chọn. SQL kiểm tra lại marker và chủ sở hữu trước khi phát sinh lệnh xóa. Không dùng `FORCE`. Nếu còn kết nối, dừng và kiểm tra kết nối đó.

```powershell
@'
SELECT EXISTS (
    SELECT FROM pg_database d JOIN pg_roles r ON r.oid=d.datdba
    WHERE d.datname=:'test_db' AND r.rolname=:'test_role'
      AND shobj_description(d.oid, 'pg_database')=:'test_marker'
) AS verified \gset
\if :verified
SELECT format('DROP DATABASE %I', :'test_db') \gexec
SELECT format('DROP ROLE %I', :'test_role') \gexec
SELECT NOT EXISTS (SELECT FROM pg_database WHERE datname=:'test_db')
   AND NOT EXISTS (SELECT FROM pg_roles WHERE rolname=:'test_role') AS cleanup_complete;
\else
\echo Refusing cleanup because the disposable database identity did not match.
\endif
'@ | & psql @psqlArgs
```

## Điều kiện trước khi thử Gemini thật

- Tất cả ca PostgreSQL mock PASS, không skip, không lỗi teardown. Kiểm tra giao diện với mock cho các thao tác mở trang, refresh, Upload, chọn, hủy và lưu.
- Kiểm tra quyền gửi toàn bộ JPG gốc LAN DUY LINH, SHA-256 và đúng ô cần hỗ trợ. Fixture của bộ test dùng ảnh tổng hợp và không xác minh chất lượng OCR của ảnh thật.
- Xác nhận project Gemini dành riêng cho thử nghiệm, model và quota còn phù hợp, phê duyệt xử lý dữ liệu đã sẵn sàng. Chỉ thử một lượt theo yêu cầu của người dùng sau khi có phê duyệt.
