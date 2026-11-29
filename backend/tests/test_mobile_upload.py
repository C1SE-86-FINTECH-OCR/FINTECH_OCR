"""Actual current-parser/OCR uploads in isolated fixture DBs; never main or Gemini."""
from decimal import Decimal
from io import BytesIO

import fitz
from PIL import Image, ImageDraw, ImageFont
import pytest
import httpx
from fastapi.testclient import TestClient

from app import main
from app.core import make_token
# Standalone fixtures: main does not contain the private research test helper.
"""Shared isolated API fixtures retained independently of retired legacy suites."""
import os,secrets
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine,text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session,sessionmaker
from sqlalchemy.pool import StaticPool
import app.core as core
import app.main as api_main
from app.models import Invoice,InvoiceFile,User

@pytest.fixture
def api_env(tmp_path, monkeypatch):
    pg_url = os.environ.get('FINTECH_OCR_ISOLATED_PG_URL')
    if pg_url:
        url = make_url(pg_url)
        if (url.get_backend_name() != 'postgresql' or url.host not in ('127.0.0.1', 'localhost')
                or url.database != 'fintech_travel_upgrade_test'):
            raise RuntimeError('Use a disposable local PostgreSQL database named fintech_travel_upgrade_test')
        schema = 'test_' + secrets.token_hex(8)
        test_engine = create_engine(url, connect_args={'options': f'-c search_path={schema} -c timezone=UTC'})
        with test_engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA {schema}'))
    else:
        test_engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    core.Base.metadata.create_all(test_engine)
    TestSession = sessionmaker(bind=test_engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(api_main, "engine", test_engine)
    monkeypatch.setattr(api_main, "storage_dir", lambda: tmp_path)

    def override_db():
        with TestSession() as db:
            yield db

    api_main.app.dependency_overrides[core.db_session] = override_db
    api_main.app.state.phase2_test_session = TestSession
    api_main.app.state.phase2_upload_path = tmp_path
    test_password = secrets.token_urlsafe(24)
    with TestSession() as db:
        users = {}
        for role, email in (
            ("admin", "admin@phase2.test"),
            ("accountant", "accountant@phase2.test"),
            ("employee", "employee1@phase2.test"),
            ("employee", "employee2@phase2.test"),
        ):
            user = User(
                full_name=f"Test {role}",
                email=email,
                role=role,
                status="active",
                password_hash=core.hash_password(test_password),
            )
            db.add(user)
            db.flush()
            users[email] = user.id

        for number, owner_id, seller, amount in (
            ("PAGE-001", users["employee1@phase2.test"], "Alpha Supplies", 100),
            ("PAGE-002", users["employee1@phase2.test"], "Beta Supplies", 200),
            ("PAGE-003", users["employee1@phase2.test"], "=HYPERLINK(\"https://example.invalid\",\"x\")", 300),
            ("OTHER-001", users["employee2@phase2.test"], "Other Employee Co", 400),
        ):
            (tmp_path / f"{number}.pdf").write_bytes(b"%PDF-1.4\nsynthetic test file\n%%EOF")
            file_record = InvoiceFile(
                uploaded_by=owner_id,
                original_filename=f"{number}.pdf",
                file_type="pdf",
                mime_type="application/pdf",
                file_size_bytes=10,
                storage_key=f"{number}.pdf",
                checksum_sha256=number,
            )
            db.add(file_record)
            db.flush()
            db.add(
                Invoice(
                    file_id=file_record.id,
                    invoice_number=number,
                    seller_name=seller,
                    total_amount=amount,
                    approval_status="draft",
                    validation_status="needs_review",
                    lookup_status="not_checked",
                    document_type="unknown",
                )
            )
        db.commit()

    try:
        with TestClient(api_main.app) as client:
            yield client, users, test_password
    finally:
        api_main.app.dependency_overrides.clear()
        del api_main.app.state.phase2_test_session
        del api_main.app.state.phase2_upload_path
        test_engine.dispose()

from app.mobile_gateway import GatewayConfig, create_gateway


@pytest.mark.parametrize('email,role', [('employee1@phase2.test', 'employee'),
                                      ('accountant@phase2.test', 'accountant'),
                                      ('admin@phase2.test', 'admin')])
def test_mobile_gate_real_login_and_roles_in_isolated_database(api_env, tmp_path, email, role):
    backend, _, password = api_env
    (tmp_path / 'index.html').write_text('isolated-mobile-app', encoding='utf-8')
    config = GatewayConfig('https://fixture.ngrok-free.dev', '', '', tmp_path,
                           'isolated-launcher-key-' * 3,
                           access_password='isolated-gateway-password-only-123')

    def forward(request):
        result = backend.request(request.method, request.url.raw_path.decode(),
                                 headers=dict(request.headers), content=request.content)
        headers = {k: v for k, v in result.headers.items() if k.lower() not in ('content-length', 'content-encoding')}
        return httpx.Response(result.status_code, headers=headers, stream=httpx.ByteStream(result.content))

    with TestClient(create_gateway(config, transport=httpx.MockTransport(forward)),
                    base_url=config.public_url) as phone:
        assert phone.post('/api/v1/auth/login', json={'email': email, 'password': password}).status_code == 401
        assert phone.post('/__mobile/login', data={'password': config.access_password},
                          headers={'origin': config.public_url}, follow_redirects=False).status_code == 303
        login = phone.post('/api/v1/auth/login', json={'email': email, 'password': password},
                           headers={'origin': config.public_url})
        assert login.status_code == 200
        headers = {'authorization': 'Bearer ' + login.json()['access_token']}
        me = phone.get('/api/v1/auth/me', headers=headers)
        assert me.status_code == 200 and me.json()['role'] == role
        assert phone.get('/api/v1/invoices', headers=headers).status_code == 200
        assert phone.get('/api/v1/users', headers=headers).status_code == (200 if role == 'admin' else 403)


@pytest.mark.parametrize('extension', ['xml', 'pdf', 'pdf_scan', 'jpg', 'png'])
def test_mobile_supported_files_use_existing_upload_ocr_and_permissions(api_env, monkeypatch, extension):
    client, users, _ = api_env
    monkeypatch.setattr(main.settings, 'ocr_invoice_gemini_enabled', False)
    monkeypatch.setattr(main.settings, 'ocr_local_preview_enabled', False)
    monkeypatch.setattr(main.settings, 'ocr_pipeline', 'current')
    lines = ['HOA DON BAN HANG', 'So hoa don: UI-2026', 'Ngay lap: 01/01/2026',
             'Currency: VND', 'Tong tien thanh toan: 100.000']
    if extension == 'xml':
        data = b'<HDon><DLHDon><TTChung><SHDon>UI-2026</SHDon><NLap>2026-01-01</NLap><DVTTe>VND</DVTTe></TTChung><NDHDon><NBan><Ten>ISOLATED TEST COMPANY</Ten></NBan><TToan><TgTCThue>100000</TgTCThue><TgTThue>0</TgTThue><TgTTTBSo>100000</TgTTTBSo></TToan></NDHDon></DLHDon></HDon>'
        mime = 'application/xml'
    elif extension == 'pdf':
        with fitz.open() as document:
            page = document.new_page()
            page.insert_text((40, 80), '\n'.join(lines[:-1]), fontsize=18)
            page = document.new_page()
            page.insert_text((40, 80), lines[-1], fontsize=18)
            data = document.tobytes()
        mime = 'application/pdf'
    else:
        image = Image.new('RGB', (1400, 650), 'white')
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=36)
        for index, line in enumerate(lines):
            draw.text((50, 60 + index * 90), line, fill='black', font=font)
        output = BytesIO()
        image.save(output, format='JPEG' if extension == 'jpg' else 'PNG')
        data = output.getvalue()
        mime = 'image/jpeg' if extension == 'jpg' else 'image/png'
        if extension == 'pdf_scan':
            with fitz.open() as document:
                page = document.new_page(width=700, height=325)
                page.insert_image(page.rect, stream=data)
                data = document.tobytes()
            mime = 'application/pdf'
            extension = 'pdf'
    headers = {'Authorization': 'Bearer ' + make_token(users['employee1@phase2.test'], 'employee')}
    response = client.post('/api/v1/invoices/upload', headers=headers,
                           files={'file': ('mobile-fixture.'+extension, data, mime)})
    assert response.status_code == 201
    result = response.json()
    assert result['id'] and result['ocr'].get('reason') != 'extraction_failed'
    assert result['extraction_state']['status'] != 'failed'
    assert result['total_amount'] is not None
    assert Decimal(str(result['total_amount'])) == Decimal('100000')
    other = {'Authorization': 'Bearer ' + make_token(users['employee2@phase2.test'], 'employee')}
    assert client.get('/api/v1/invoices/'+str(result['id']), headers=other).status_code == 404
    assert client.get('/api/v1/invoices/'+str(result['id']), headers=headers).status_code == 200
