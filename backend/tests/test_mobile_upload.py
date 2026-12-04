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


@pytest.mark.parametrize('system_enabled,provider_status,http_status', [
    (False, None, None), (True, 'completed', None), (True, 'failed', 503), (True, 'failed', 429),
])
def test_upload_automatically_reviews_with_system_policy(api_env, monkeypatch, system_enabled, provider_status, http_status):
    from uuid import uuid4
    from app.ocr_runtime import OCRResult

    client, users, _ = api_env
    monkeypatch.setattr(main.settings, 'gemini_vision_system_policy_enabled', False)
    monkeypatch.setattr(main.settings, 'gemini_vision_authorized_uploads_only', system_enabled)
    monkeypatch.setattr(main.settings, 'gemini_vision_sharing_mode', 'admin_approval')
    progress = uuid4()
    headers = {'Authorization': 'Bearer ' + make_token(users['employee1@phase2.test'], 'employee')}
    source_bytes = BytesIO()
    Image.new('RGB', (48, 48), 'white').save(source_bytes, format='PNG')
    events = []

    def local_ocr(*args, **kwargs):
        assert kwargs['allow_llm'] is False
        assert main._upload_progress_file(users['employee1@phase2.test'], progress).read_text() == 'ocr'
        events.append('ocr')
        return OCRResult({'document_type': 'bill', 'total_amount': Decimal('100')}, [], 'Sample', 'test',
                         {'source_format': 'png', 'used_pipeline': 'current'})

    def vision(db, request, **kwargs):
        assert request.mode == 'review' and not request.image_transfer_confirmed and request.sharing_terms_version is None
        assert kwargs['automatic']
        assert kwargs['load_invoice']().total_amount == Decimal('100')
        kwargs['on_dispatch']({'stage': 'primary'})
        assert main._upload_progress_file(users['employee1@phase2.test'], progress).read_text() == 'ai'
        events.append('ai')
        return {'status': provider_status, 'reason': {503: 'provider_error', 429: 'rate_limit'}.get(http_status),
                'http_status': http_status}

    monkeypatch.setattr(main, 'extract_document', local_ocr)
    monkeypatch.setattr(main, 'request_invoice_vision', vision)
    form = {'progress_id': str(progress)}
    response = client.post('/api/v1/invoices/upload', headers=headers, data=form,
                           files={'file': ('synthetic.png', source_bytes.getvalue(), 'image/png')})
    assert response.status_code == 201
    assert events == (['ocr', 'ai'] if system_enabled else ['ocr'])
    payload = response.json()
    assert Decimal(str(payload['total_amount'])) == Decimal('100')
    assert payload['upload_vision']['status'] == (provider_status or 'unavailable')
    assert payload['upload_vision'].get('http_status') == http_status
    assert client.get(f'/api/v1/invoices/upload-progress/{progress}', headers=headers).json() == {'stage': None}


@pytest.mark.parametrize('ext,need_ai', [
    ('pdf', True), ('pdf', False), ('xml', True), ('xml', False),
])
def test_document_upload_keeps_local_values_with_system_policy(api_env, monkeypatch, ext, need_ai):
    from unittest.mock import Mock
    from app.ocr_runtime import OCRResult

    client, users, _ = api_env
    monkeypatch.setattr(main.settings, 'gemini_vision_system_policy_enabled', False)
    monkeypatch.setattr(main.settings, 'gemini_vision_authorized_uploads_only', need_ai)
    monkeypatch.setattr(main.settings, 'gemini_vision_sharing_mode', 'user_attestation' if need_ai else 'admin_approval')
    monkeypatch.setattr(main.settings, 'gemini_auto_policy_enabled', False)
    monkeypatch.setattr(main.settings, 'gemini_auto_policy_mode', 'manifest')
    if ext == 'pdf':
        with fitz.open() as document:
            document.new_page()
            document.new_page()
            content = document.tobytes()
    else:
        content = b'<HDon><DLHDon><TTChung><SHDon>001</SHDon></TTChung><NDHDon><NBan/></NDHDon></DLHDon></HDon>'
    monkeypatch.setattr(main, 'extract_document', lambda *args, **kwargs: OCRResult(
        {'document_type': 'bill', 'total_amount': Decimal('100')}, [], 'Sample', 'test',
        {'source_format': ext, 'used_pipeline': 'current'}))
    review = Mock(return_value={'status': 'completed'})
    monkeypatch.setattr(main, 'request_invoice_vision', review)
    headers = {'Authorization': 'Bearer ' + make_token(users['employee1@phase2.test'], 'employee')}
    response = client.post('/api/v1/invoices/upload', headers=headers,
                           files={'file': (f'synthetic.{ext}', content, f'application/{ext}')})
    assert response.status_code == 201
    assert response.json()['total_amount'] == 100
    if need_ai:
        review.assert_called_once()
        assert review.call_args.args[1].sharing_scope is None
        assert not review.call_args.args[1].image_transfer_confirmed
    else:
        assert response.json()['upload_vision']['reason'] == 'system_sharing_disabled'
        review.assert_not_called()


def test_lookup_confirmation_is_scoped_and_does_not_verify_invoice(api_env, monkeypatch):
    from app.ocr_runtime import OCRResult

    client, users, _ = api_env
    monkeypatch.setattr(main.settings, 'gemini_vision_system_policy_enabled', False)
    monkeypatch.setattr(main, 'extract_document', lambda *args, **kwargs: OCRResult(
        {'document_type': 'bill', 'total_amount': Decimal('100')}, [],
        'Tra cứu tại https://asiainvoice.vn/tra-cuu\nMã tra cứu: SYNTH-01', 'test',
        {'source_format': 'png', 'used_pipeline': 'current'}))
    owner = {'Authorization': 'Bearer ' + make_token(users['employee1@phase2.test'], 'employee')}
    other = {'Authorization': 'Bearer ' + make_token(users['employee2@phase2.test'], 'employee')}
    source = BytesIO()
    Image.new('RGB', (48, 48), 'white').save(source, format='PNG')
    created = client.post('/api/v1/invoices/upload', headers=owner,
                          files={'file': ('synthetic.png', source.getvalue(), 'image/png')}).json()
    path = f"/api/v1/invoices/{created['id']}"
    request = {'provider_id': 'asia', 'lookup_code': 'SYNTH-01'}
    assert client.post(path + '/lookup-confirmations', json=request, headers=other).status_code == 404
    assert client.post(path + '/lookup-confirmations',
        json={**request, 'verification_url': 'https://evil.com'}, headers=owner).status_code == 422
    confirmed = client.post(path + '/lookup-confirmations', json=request, headers=owner)
    assert confirmed.status_code == 200
    assert confirmed.json()['fields']['lookup_code'] == 'SYNTH-01'
    assert confirmed.json()['url'] == 'https://asiainvoice.vn/tra-cuu'
    detail = client.get(path, headers=owner).json()
    assert detail['invoice_lookup']['confirmations'][0]['source'] == 'employee_confirmed'
    assert detail['lookup_status'] == created['lookup_status']


def test_cancel_owned_unsubmitted_draft_removes_source_and_ocr(api_env, monkeypatch, tmp_path):
    from datetime import datetime, timezone
    from app.ocr_runtime import OCRResult
    from app.models import AuditLog, ExtractionRun, InvoiceItem
    from app.invoice_vision import _save_attempt
    from sqlalchemy import select

    client, users, _ = api_env
    monkeypatch.setattr(main.settings, 'gemini_vision_system_policy_enabled', False)
    monkeypatch.setattr(main, 'extract_document', lambda *args, **kwargs: OCRResult(
        {'document_type': 'bill', 'total_amount': Decimal('100')},
        [{'line_no': 1, 'description': 'Sample', 'amount': Decimal('100')}],
        'Sample', 'test', {'source_format': 'png', 'used_pipeline': 'current'}))
    source = BytesIO()
    Image.new('RGB', (48, 48), 'white').save(source, format='PNG')
    owner = {'Authorization': 'Bearer ' + make_token(users['employee1@phase2.test'], 'employee')}
    other = {'Authorization': 'Bearer ' + make_token(users['employee2@phase2.test'], 'employee')}
    response = client.post('/api/v1/invoices/upload', headers=owner,
                           files={'file': ('synthetic.png', source.getvalue(), 'image/png')})
    assert response.status_code == 201
    invoice_id = response.json()['id']
    path = f'/api/v1/invoices/{invoice_id}'
    session = main.app.state.phase2_test_session
    with session() as db:
        record = db.get(Invoice, invoice_id)
        source_path = tmp_path / record.source_file.storage_key
        record.approval_status = 'pending'
        db.commit()
    assert client.delete(path, headers=other).status_code == 404
    assert client.delete(path, headers=owner).status_code == 409 and source_path.is_file()
    with session() as db:
        db.get(Invoice, invoice_id).approval_status = 'draft'
        run = db.scalar(select(ExtractionRun).where(ExtractionRun.invoice_id == invoice_id))
        attempt = {'status': 'in_progress', 'origin': 'upload', 'model': 'gemini-3.1-flash-lite',
                   'reserved_at': datetime.now(timezone.utc).isoformat()}
        _save_attempt(run, 'fixture-attempt', attempt)
        db.commit()
    assert client.get(path, headers=owner).json()['can_cancel']
    assert client.delete(path, headers=owner).status_code == 409
    assert source_path.is_file()
    with session() as db:
        run = db.scalar(select(ExtractionRun).where(ExtractionRun.invoice_id == invoice_id))
        _save_attempt(run, 'fixture-attempt', {**attempt, 'status': 'failed'})
        db.commit()
    source_path.rename(tmp_path / f'.deleted-invoice-{invoice_id}')
    assert client.delete(path, headers=owner).status_code == 204
    assert client.get(path, headers=owner).status_code == 404 and not source_path.exists()
    with session() as db:
        assert db.get(Invoice, invoice_id) is None
        assert db.scalar(select(ExtractionRun).where(ExtractionRun.invoice_id == invoice_id)) is None
        assert db.scalar(select(InvoiceItem).where(InvoiceItem.invoice_id == invoice_id)) is None
        assert db.scalar(select(AuditLog).where(AuditLog.entity_id == invoice_id,
                                                AuditLog.action == 'invoice.deleted')) is not None
        assert db.scalar(select(AuditLog).where(AuditLog.entity_type == 'vision_quota',
            AuditLog.action == 'vision.reserve.gemini-3.1-flash-lite')) is not None
        assert db.scalar(select(Invoice.id).where(Invoice.invoice_number == 'OTHER-001'))
