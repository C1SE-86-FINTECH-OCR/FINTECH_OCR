"""Opt-in Hybrid OCR integration tests. Run this file alone."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import os
import re
import sys
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
from PIL import Image
import psycopg
import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool


FIELD = 'items[1].unit'
IDENTITY = """
    SELECT current_database(), session_user, current_user,
           pg_catalog.shobj_description(d.oid, 'pg_database'),
           d.datdba = r.oid,
           r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
               OR r.rolbypassrls OR EXISTS (SELECT FROM pg_catalog.pg_auth_members WHERE member=r.oid)
    FROM pg_catalog.pg_database d JOIN pg_catalog.pg_roles r ON r.rolname = session_user
    WHERE d.datname = current_database()
"""


@pytest.fixture(scope='module')
def isolated_target():
    dsn = os.getenv('FINTECH_HYBRID_TEST_DSN')
    nonce = os.getenv('FINTECH_HYBRID_TEST_NONCE')
    if not dsn and not nonce:
        pytest.skip('Explicit disposable PostgreSQL target required')
    if 'app.core' in sys.modules or not re.fullmatch('[a-f0-9]{24}', nonce or ''):
        pytest.fail('Run only this file with a fresh test nonce and no application imports', pytrace=False)
    database = f'fintech_hybrid_{nonce}'
    role = f'hybrid_runner_{nonce}'
    try:
        url = make_url(dsn or '')
        from pathlib import Path
        env_file = Path(__file__).resolve().parents[1] / '.env'
        application_urls = (os.getenv('DATABASE_URL'), dotenv_values(env_file).get('DATABASE_URL'))
        application_databases = {make_url(value).database for value in application_urls if value}
    except (ValueError, TypeError):
        pytest.fail('Invalid test or application database configuration', pytrace=False)
    except Exception:
        pytest.fail('Could not verify database configuration', pytrace=False)
    if (url.drivername != 'postgresql+psycopg' or url.host != '127.0.0.1' or not url.port
            or url.query or url.database != database or url.username != role or not url.password
            or database in application_databases):
        pytest.fail('Refusing a target other than the dedicated loopback database and role', pytrace=False)
    expected = (database, role, role, f'FINTECH-HYBRID-TEST:{nonce}', True, False)
    return url, expected


def _connect_test_database(url, expected, schema):
    # Docker can forward this Windows loopback socket to a container interface.
    # Validate the destination here and the database/role identity via SQL.
    conn = psycopg.connect(host='127.0.0.1', hostaddr='127.0.0.1', port=url.port,
                           dbname=url.database, user=url.username, password=url.password,
                           connect_timeout=5, options=f'-c search_path={schema} -c lock_timeout=15000',
                           autocommit=True)
    try:
        if conn.execute(IDENTITY).fetchone() != expected:
            pytest.fail('PostgreSQL identity or disposable database marker did not match', pytrace=False)
        conn.autocommit = False
        return conn
    except BaseException:
        conn.close()
        raise


def test_identity_through_docker_port_forwarding(monkeypatch):
    url = make_url('postgresql+psycopg://hybrid_runner_test:dummy@127.0.0.1:55432/fintech_hybrid_test')
    expected = (url.database, url.username, url.username, 'FINTECH-HYBRID-TEST:test', True, False)
    conn = Mock()

    def query(sql):
        # Simulate PostgreSQL reporting the container address if queried.
        identity = expected[:3] + ('172.19.0.12',) + expected[3:] if 'inet_server_addr()' in sql else expected
        return Mock(fetchone=Mock(return_value=identity))

    conn.execute.side_effect = query
    connect = Mock(return_value=conn)
    monkeypatch.setattr(psycopg, 'connect', connect)
    assert _connect_test_database(url, expected, 'hybrid_case_test') is conn
    assert connect.call_args.kwargs['host'] == connect.call_args.kwargs['hostaddr'] == '127.0.0.1'
    assert connect.call_args.kwargs['port'] == url.port
    conn.close.assert_not_called()

    conn.execute.side_effect = None
    conn.execute.return_value.fetchone.return_value = (*expected[:-1], True)
    with pytest.raises(pytest.fail.Exception, match='identity'):
        _connect_test_database(url, expected, 'hybrid_case_test')
    conn.close.assert_called_once()


@pytest.fixture
def sandbox_engine(isolated_target):
    url, expected = isolated_target
    schema = f'hybrid_case_{uuid4().hex}'

    def connect():
        return _connect_test_database(url, expected, schema)

    engine = create_engine('postgresql+psycopg://', creator=connect, poolclass=NullPool)
    created = False
    try:
        with engine.begin() as conn:
            conn.execute(text('SELECT pg_advisory_xact_lock(820261130)'))
            occupied = conn.scalar(text("""
                SELECT EXISTS (
                    SELECT FROM pg_catalog.pg_namespace
                    WHERE nspname NOT IN ('public', 'information_schema') AND nspname !~ '^pg_'
                    UNION ALL
                    SELECT FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname='public'
                    UNION ALL
                    SELECT FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
                    WHERE n.nspname='public'
                )
            """))
            if occupied:
                pytest.fail('Target is not empty. No test schema was created.', pytrace=False)
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        yield engine
    finally:
        try:
            if created:
                with engine.begin() as conn:
                    conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
                    assert conn.scalar(text('SELECT to_regnamespace(:name)'), {'name': schema}) is None
        finally:
            engine.dispose()


@pytest.fixture(scope='module')
def runtime(isolated_target):
    # The app-wide engine is intentionally inert. Only the overridden dependency
    # acquires PostgreSQL sessions through the guarded test engine.
    with pytest.MonkeyPatch.context() as patch:
        for key, value in {'DATABASE_URL': 'sqlite:///:memory:', 'APP_ENV': 'testing',
                           'GEMINI_ENABLED': 'false', 'GEMINI_VISION_ENABLED': 'false',
                           'OCR_LOCAL_PREVIEW_ENABLED': 'false', 'JWT_SECRET': uuid4().hex}.items():
            patch.setenv(key, value)
        from app import core, invoice_vision, main, models, ocr_llm
        yield SimpleNamespace(core=core, vision=invoice_vision, api=main, models=models, llm=ocr_llm)


@pytest.fixture
def hybrid(sandbox_engine, runtime, tmp_path, monkeypatch):
    rt = runtime
    db_engine = sandbox_engine
    # TestClient has an in-process transport. Default HTTP transports must never run.
    def deny_network(*args, **kwargs):
        raise AssertionError('Network HTTP is forbidden in this suite')

    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', deny_network)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', deny_network)
    rt.core.Base.metadata.create_all(db_engine)
    manifest = tmp_path / 'vision.json'
    grants = []

    def write_manifest():
        manifest.write_text(json.dumps({'documents': grants}), encoding='utf-8')

    settings = rt.core.settings
    for key, value in {
        'gemini_enabled': False, 'gemini_vision_enabled': True, 'gemini_vision_allow_image_transfer': True,
        'gemini_vision_model': rt.llm._VISION_MODEL, 'gemini_vision_manifest': str(manifest),
        'gemini_api_key': SecretStr('mock-not-a-key'), 'gemini_free_tier_confirmed': True,
        'gemini_billing_disabled_confirmed': True, 'gemini_paid_tier_confirmed': False,
        'gemini_data_processing_approved': True, 'gemini_free_tier_reference': 'test',
        'gemini_approval_reference': 'test', 'gemini_requests_per_minute': 5,
        'gemini_requests_per_day': 20, 'gemini_rate_limit_cooldown_seconds': 60,
    }.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(rt.api, 'storage_dir', lambda: tmp_path)
    monkeypatch.setattr(rt.llm, '_provider', None)
    monkeypatch.setattr(rt.llm, '_VISION_GATE', rt.llm._GeminiRequestGate())
    reply = {'cells': [{'field': FIELD, 'value': {'value': 'Thùng', 'evidence': '10 Thùng'}}]}
    transport = Mock(return_value=json.dumps(reply))
    monkeypatch.setattr(rt.llm, '_request_vision', transport)

    pids = []

    def db_dependency():
        with Session(db_engine) as db:
            pids.append(db.scalar(text('SELECT pg_backend_pid()')))
            yield db

    monkeypatch.setitem(rt.api.app.dependency_overrides, rt.core.db_session, db_dependency)
    m = rt.models
    with Session(db_engine) as db:
        user = m.User(full_name='Test employee', email='hybrid@example.invalid',
                      password_hash='unused', role='employee')
        db.add(user)
        db.flush()
        user_id = user.id
        db.commit()
    headers = {'Authorization': 'Bearer ' + rt.core.make_token(user_id, 'employee')}

    def make_invoice():
        filename = uuid4().hex + '.png'
        buffer = BytesIO()
        with Image.new('RGB', (100, 100), color='white') as image:
            image.save(buffer, format='PNG')
        data = buffer.getvalue()
        digest = sha256(data).hexdigest()
        (tmp_path / filename).write_bytes(data)
        if not any(grant['sha256'] == digest for grant in grants):
            grants.append({'sha256': digest, 'data_class': 'sample', 'non_sensitive_confirmed': True,
                           'image_transfer_approved': True, 'approval_reference': 'test'})
            write_manifest()
        items = [
            {'line_no': 1, 'description': 'Synthetic item', 'unit': None,
             'quantity': '10', 'unit_price': '50', 'amount': '500'},
            {'line_no': 2, 'description': 'Other item', 'unit': 'box',
             'quantity': '1', 'unit_price': '100', 'amount': '100'},
        ]
        original = {'document_type': 'bill', 'items': items, '_ocr': {
            'source_format': 'png', 'used_pipeline': 'current',
            'evidence': {'pages': [{'page': 1, 'source': 'image-ocr', 'coordinate_space': 'raster',
                                    'raster_size': [100, 100]}]},
            'retail': {'version': 1, 'kind': 'retail_receipt', 'fields': {}, 'items': [
                {'line_no': 1, 'page': 1, 'cell_observations': {
                    'unit': {'state': 'conflict', 'source_observed': True, 'boxes': [[20, 20, 60, 60]]},
                }},
            ]},
        }}
        original['_ocr']['vision_assistance'] = rt.vision.assess_vision_assistance(original, items, original['_ocr'])
        with Session(db_engine) as db:
            source = m.InvoiceFile(uploaded_by=user_id, original_filename=filename, file_type='png',
                                   mime_type='image/png', file_size_bytes=len(data), storage_key=filename,
                                   checksum_sha256=digest)
            invoice = m.Invoice(source_file=source, document_type='bill', total_amount=648, subtotal=600,
                                vat_rate=8, vat_amount=48, seller_tax_code='0123456789')
            db.add(invoice)
            db.flush()
            for item in items:
                values = {key: Decimal(value) if key in ('quantity', 'unit_price', 'amount') else value
                          for key, value in item.items()}
                db.add(m.InvoiceItem(invoice_id=invoice.id, **values))
            run = m.ExtractionRun(invoice_id=invoice.id, method='mock-ocr', extracted_json=original)
            db.add(run)
            db.flush()
            invoice_id, run_id = invoice.id, run.id
            db.commit()
        return SimpleNamespace(id=invoice_id, run_id=run_id, path=tmp_path / filename,
                               url=f'/api/v1/invoices/{invoice_id}', original=original)

    # Deliberately avoid TestClient's context manager, which invokes app lifespan.
    def request(method, path, **kwargs):
        client = TestClient(rt.api.app, raise_server_exceptions=False)
        try:
            return client.request(method, path, headers=headers, **kwargs)
        finally:
            client.close()

    def proposal(invoice, **kwargs):
        body = {'extraction_run_id': invoice.run_id, 'fields': [FIELD], 'image_transfer_confirmed': True, **kwargs}
        return request('POST', invoice.url + '/vision-proposals', json=body)

    return SimpleNamespace(**vars(rt), engine=db_engine, transport=transport, grants=grants,
                           write_manifest=write_manifest, request=request, proposal=proposal,
                           make_invoice=make_invoice, pids=pids, user_id=user_id)


def attempts(hybrid, invoice):
    with Session(hybrid.engine) as db:
        return hybrid.vision._attempts(db.get(hybrid.models.ExtractionRun, invoice.run_id))


def set_attempt_times(hybrid, invoice, **times):
    with Session(hybrid.engine) as db:
        run = db.get(hybrid.models.ExtractionRun, invoice.run_id)
        key, attempt = next(iter(hybrid.vision._attempts(run).items()))
        hybrid.vision._save_attempt(run, key, {**attempt, **times})
        db.commit()


def test_two_connections_single_dispatch_and_replay(hybrid):
    invoice = hybrid.make_invoice()
    received, release = Event(), Event()
    reply = hybrid.transport.return_value

    def hold_transport(*args, **kwargs):
        received.set()
        assert release.wait(10), 'Second transaction did not reach its lock'
        return reply

    hybrid.transport.side_effect = hold_transport
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(hybrid.proposal, invoice)
        try:
            assert received.wait(6), 'First request never reached mock Gemini'
            assert next(iter(attempts(hybrid, invoice).values()))['status'] == 'in_progress'
            second = pool.submit(hybrid.proposal, invoice)
            deadline = monotonic() + 5
            while monotonic() < deadline:
                if len(hybrid.pids) == 2:
                    with hybrid.engine.connect() as conn:
                        waiting = conn.scalar(text("""
                            SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid=:pid
                        """), {'pid': hybrid.pids[1]})
                    if waiting:
                        break
                sleep(0.05)
            else:
                pytest.fail('Second PostgreSQL session never waited on a lock')
            assert len(set(hybrid.pids)) == 2
        finally:
            release.set()
        a, b = first.result(timeout=10), second.result(timeout=10)
    assert a.status_code == b.status_code == 200
    assert a.json()['status'] == 'completed'
    assert b.json()['reused'] and b.json()['proposal'] == a.json()['proposal']
    assert len(attempts(hybrid, invoice)) == 1
    replay = hybrid.proposal(invoice)
    assert replay.status_code == 200 and replay.json()['reused']
    hybrid.transport.assert_called_once()


def test_interruption_after_commit_does_not_redispatch(hybrid, monkeypatch):
    invoice = hybrid.make_invoice()
    compare = hybrid.vision.compare_invoice_image

    def stop_before_transport(*args, **kwargs):
        assert next(iter(attempts(hybrid, invoice).values()))['status'] == 'in_progress'
        raise RuntimeError('Simulated worker interruption after commit')

    monkeypatch.setattr(hybrid.vision, 'compare_invoice_image', stop_before_transport)
    assert hybrid.proposal(invoice).status_code == 500
    monkeypatch.setattr(hybrid.vision, 'compare_invoice_image', compare)
    assert hybrid.proposal(invoice).json()['status'] == 'in_progress'
    set_attempt_times(hybrid, invoice,
                      reserved_at=(datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat())
    replay = hybrid.proposal(invoice)
    assert replay.status_code == 200
    assert (replay.json()['status'], replay.json()['reason'], replay.json()['reused']) == (
        'deferred', 'dispatch_unconfirmed', True)
    hybrid.transport.assert_not_called()


def test_429_cooldown_is_shared_between_invoices(hybrid, monkeypatch):
    first, second = hybrid.make_invoice(), hybrid.make_invoice()
    error = RuntimeError('mock 429')
    error.code = 429
    error.response = SimpleNamespace(headers={'Retry-After': '120'})
    hybrid.transport.side_effect = error
    result = hybrid.proposal(first)
    assert result.status_code == 200 and result.json()['reason'] == 'rate_limit'
    recorded = next(iter(attempts(hybrid, first).values()))
    assert (datetime.fromisoformat(recorded['cooldown_until'])
            - datetime.fromisoformat(recorded['reserved_at'])).total_seconds() >= 120

    # A fresh in-process limiter plus a new PostgreSQL connection models a worker
    # with no memory of the upstream response.
    monkeypatch.setattr(hybrid.llm, '_VISION_GATE', hybrid.llm._GeminiRequestGate())
    hybrid.transport.side_effect = None
    deferred = hybrid.proposal(second)
    assert deferred.status_code == 200 and deferred.json()['status'] == 'deferred'
    assert deferred.json()['reason'] == 'rate_limit'
    assert hybrid.pids[0] != hybrid.pids[1]
    assert not attempts(hybrid, second)
    hybrid.transport.assert_called_once()
    set_attempt_times(hybrid, first, cooldown_until=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat())
    assert hybrid.proposal(second).json()['status'] == 'completed'
    assert hybrid.transport.call_count == 2


@pytest.mark.parametrize('period,blocked_age,allowed_age', [
    ('minute', timedelta(seconds=15), timedelta(seconds=61)),
    ('day', timedelta(hours=23), timedelta(hours=24, seconds=1)),
])
def test_shared_rolling_quota(hybrid, monkeypatch, period, blocked_age, allowed_age):
    setting = 'gemini_requests_per_minute' if period == 'minute' else 'gemini_requests_per_day'
    monkeypatch.setattr(hybrid.core.settings, setting, 1)
    first, second = hybrid.make_invoice(), hybrid.make_invoice()
    assert hybrid.proposal(first).json()['status'] == 'completed'
    monkeypatch.setattr(hybrid.llm, '_VISION_GATE', hybrid.llm._GeminiRequestGate())
    set_attempt_times(hybrid, first, reserved_at=(datetime.now(timezone.utc) - blocked_age).isoformat())
    blocked = hybrid.proposal(second)
    assert blocked.status_code == 200 and blocked.json()['reason'] == 'rate_limit'
    assert not attempts(hybrid, second)
    hybrid.transport.assert_called_once()
    set_attempt_times(hybrid, first, reserved_at=(datetime.now(timezone.utc) - allowed_age).isoformat())
    assert hybrid.proposal(second).json()['status'] == 'completed'
    assert hybrid.transport.call_count == 2


@pytest.mark.parametrize('scenario,status,reason', [
    ('revoked', 403, 'image_not_approved'),
    ('source', 409, 'vision_source_hash_mismatch'),
    ('run', 409, 'stale_extraction_run'),
    ('locked', 409, 'vision_invoice_not_editable'),
    ('travel_locked', 409, 'vision_invoice_not_editable'),
])
def test_rechecks_eligibility_even_after_proposal_exists(hybrid, scenario, status, reason):
    invoice = hybrid.make_invoice()
    assert hybrid.proposal(invoice).json()['status'] == 'completed'
    if scenario == 'revoked':
        hybrid.grants.clear()
        hybrid.write_manifest()
    elif scenario == 'source':
        invoice.path.write_bytes(b'changed')
    else:
        with Session(hybrid.engine) as db:
            if scenario == 'run':
                db.add(hybrid.models.ExtractionRun(invoice_id=invoice.id, method='later',
                                                   extracted_json=invoice.original))
            elif scenario == 'locked':
                db.get(hybrid.models.Invoice, invoice.id).approval_status = 'approved'
            else:
                travel = hybrid.api.travel
                start = datetime(2020, 1, 1, tzinfo=timezone.utc)
                schedule = hybrid.models.Schedule(title='Test trip', destination='Test', starts_at=start, ends_at=start,
                                                  assigned_to=hybrid.user_id, created_by=hybrid.user_id)
                db.add(schedule)
                db.flush()
                case = travel.TravelCase(schedule_id=schedule.id, owner_id=hybrid.user_id, schedule_snapshot={},
                                         requested=648, purpose='Test', status='settlement_submitted')
                db.add(case)
                db.flush()
                db.add(travel.TravelExpense(case_id=case.id, invoice_id=invoice.id, description='Test',
                                            category='other', occurred_on=date(2020, 1, 1), amount=648))
            db.commit()
    result = hybrid.proposal(invoice)
    assert (result.status_code, result.json()['detail']) == (status, reason)
    hybrid.transport.assert_called_once()


def test_save_only_selected_cell_and_record_audit(hybrid):
    invoice = hybrid.make_invoice()
    detail = hybrid.request('GET', invoice.url)
    assert detail.status_code == 200
    initial = detail.json()
    revision = initial['vision_assistance']['revision']
    hybrid.transport.assert_not_called()
    response = hybrid.proposal(invoice, revision=revision)
    assert response.status_code == 200 and response.json()['status'] == 'completed'
    proposal = response.json()
    after_proposal = hybrid.request('GET', invoice.url).json()
    assert after_proposal['items'] == initial['items']
    m = hybrid.models
    with Session(hybrid.engine) as db:
        assert not db.scalars(select(m.InvoiceCorrection)).all()
        assert not db.scalars(select(m.AuditLog)).all()
    items = [{key: row[key] for key in ('description', 'unit')} | row['exact_values'] for row in initial['items']]
    items[0]['unit'] = 'Thùng'
    selection = {'request_key': proposal['request_key'], 'revision': revision, 'fields': [FIELD]}
    saved = hybrid.request('PUT', invoice.url, json={'items': items, 'vision_selection': selection})
    assert saved.status_code == 200, saved.text
    final = saved.json()
    assert final['items'][0] == {**initial['items'][0], 'unit': 'Thùng'}
    assert final['items'][1:] == initial['items'][1:]
    for field in ('seller_tax_code', 'buyer_tax_code', 'subtotal', 'vat_rate', 'vat_amount', 'total_amount'):
        assert final[field] == initial[field]
    with Session(hybrid.engine) as db:
        correction = db.scalars(select(m.InvoiceCorrection)).one()
        assert (correction.field_name, correction.old_value, correction.new_value, correction.corrected_by) == (
            FIELD, None, 'Thùng', hybrid.user_id)
        audit = db.scalars(select(m.AuditLog)).one()
        assert (audit.action, audit.entity_id, audit.actor_id) == ('invoice.corrected', invoice.id, hybrid.user_id)
        original = db.get(m.ExtractionRun, invoice.run_id).extracted_json
        assert original['items'] == invoice.original['items']
    stale_save = hybrid.request('PUT', invoice.url, json={'items': items, 'vision_selection': selection})
    assert stale_save.status_code == 409
    hybrid.transport.assert_called_once()
