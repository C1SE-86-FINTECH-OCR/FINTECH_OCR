"""On-demand Vision tests without a live API or database."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException
import pytest

from app import invoice_vision as vision


FIELD = 'items[1].unit'
ITEM = {'line_no': 1, 'description': 'Test item', 'unit': None,
        'quantity': '10', 'unit_price': '268000', 'amount': '2680000'}


def source_result():
    result = {'document_type': 'bill', 'items': [dict(ITEM)], 'total_amount': '2680000', '_ocr': {
        'source_format': 'png', 'used_pipeline': 'current',
        'evidence': {'pages': [{'page': 1, 'source': 'image-ocr', 'coordinate_space': 'prepared raster pixels',
                                'raster_size': [100, 100]}]},
        'retail': {'items': [{'page': 1, 'line_no': 1, 'cell_observations': {
            'unit': {'state': 'conflict', 'source_observed': True, 'boxes': [[20, 20, 60, 60]]},
        }}]},
    }}
    metadata = result['_ocr']
    metadata['vision_assistance'] = vision.assess_vision_assistance(result, result['items'], metadata)
    return result


def test_target_must_still_exist_in_saved_plan_and_current_rows():
    original = source_result()
    vision._validate_targets(original, [ITEM], [FIELD])
    for rows, fields, reason in (
        ([], [FIELD], 'stale_invoice_items'),
        ([{**ITEM, 'unit': 'hộp'}], [FIELD], 'stale_invoice_items'),
        ([ITEM], ['items[1].description'], 'vision_targets_changed'),
    ):
        with pytest.raises(HTTPException) as error:
            vision._validate_targets(original, rows, fields)
        assert error.value.detail == reason
    original['_ocr'].pop('vision_assistance')
    with pytest.raises(HTTPException) as error:
        vision._validate_targets(original, [ITEM], [FIELD])
    assert error.value.detail == 'no_vision_targets'


@pytest.mark.parametrize('kind', ['pdf', 'xml'])
def test_original_source_rejects_pdf_and_xml(tmp_path, kind):
    with pytest.raises(HTTPException) as error:
        vision._read_source(SimpleNamespace(file_type=kind), tmp_path)
    assert error.value.status_code == 415


def test_original_source_hash_is_verified(tmp_path):
    (tmp_path / 'sample.png').write_bytes(b'changed')
    file = SimpleNamespace(file_type='png', storage_key='sample.png', checksum_sha256=sha256(b'original').hexdigest())
    with pytest.raises(HTTPException) as error:
        vision._read_source(file, tmp_path)
    assert error.value.detail == 'vision_source_hash_mismatch'


def test_current_extraction_version_is_required(tmp_path):
    db = Mock()
    db.scalar.return_value = SimpleNamespace(id=8, status='completed')
    with pytest.raises(HTTPException) as error:
        vision._load_request(db, SimpleNamespace(id=1), vision.InvoiceVisionRequest(extraction_run_id=7, fields=[FIELD]),
                             [FIELD], tmp_path, Mock())
    assert error.value.detail == 'stale_extraction_run'


def test_unauthorized_invoice_is_rejected_before_budget_or_transport(tmp_path, monkeypatch):
    from app import main

    def inaccessible(*args):
        raise HTTPException(404, 'invoice_not_accessible')

    monkeypatch.setattr(main, 'invoice_allowed', inaccessible)
    monkeypatch.setattr(main, 'storage_dir', lambda: tmp_path)
    generate = Mock()
    monkeypatch.setattr(vision, 'compare_invoice_image', generate)
    with pytest.raises(HTTPException) as error:
        main.invoice_vision_proposal(1, vision.InvoiceVisionRequest(extraction_run_id=7, fields=[FIELD]),
                                     db=Mock(), user=SimpleNamespace(id=99, role='employee'))
    assert error.value.status_code == 404
    generate.assert_not_called()


@pytest.fixture
def request_fixture(monkeypatch, tmp_path):
    run = SimpleNamespace(id=7, extracted_json=source_result())
    file = SimpleNamespace(checksum_sha256=sha256(b'original').hexdigest())
    invoice = SimpleNamespace(id=1, source_file=file)
    prepare = Mock(return_value=(run, 'png', b'original'))
    reserve = Mock(return_value=None)
    monkeypatch.setattr(vision, '_load_request', prepare)
    monkeypatch.setattr(vision, '_reserve_project', reserve)
    db = Mock()
    db.get_bind.return_value.dialect.name = 'postgresql'
    settings = SimpleNamespace(gemini_vision_enabled=True, gemini_enabled=False,
                               gemini_vision_model='gemini-3.1-flash-lite')
    request = vision.InvoiceVisionRequest(extraction_run_id=7, fields=[FIELD])

    def call(session=db):
        return vision.request_invoice_vision(session, request, settings=settings, storage_root=tmp_path,
                                             load_invoice=lambda: invoice, user_id=1)
    return call, db, run, invoice, prepare, reserve


def test_saved_proposal_reused_and_only_proposal_metadata_changes(request_fixture, monkeypatch):
    call, db, run, invoice, _, reserve = request_fixture
    original = deepcopy(run.extracted_json)
    original_invoice = deepcopy(invoice)
    generate = Mock(return_value={'status': 'completed', 'proposal': {'cells': [
        {'field': FIELD, 'value': {'value': 'Thùng', 'evidence': '10 Thùng'}},
    ]}})
    monkeypatch.setattr(vision, 'compare_invoice_image', generate)
    first, second = call(), call()
    assert first['status'] == 'completed' and not first['reused']
    assert second['reused'] and second['proposal'] == first['proposal']
    assert db.commit.call_count == 2
    generate.assert_called_once()
    reserve.assert_called_once()
    assert invoice == original_invoice
    updated = deepcopy(run.extracted_json)
    assert updated['_ocr'].pop('vision_requests')['version'] == 1
    assert updated == original


def test_concurrent_request_reuses_durable_in_progress_reservation(request_fixture, monkeypatch):
    call, first_db, run, _, _, reserve = request_fixture
    entered, release = Event(), Event()

    def generate(*args, **kwargs):
        assert first_db.commit.call_count == 1
        assert next(iter(vision._attempts(run).values()))['status'] == 'in_progress'
        entered.set()
        assert release.wait(5)
        return {'status': 'failed', 'reason': 'timeout'}

    transport = Mock(side_effect=generate)
    monkeypatch.setattr(vision, 'compare_invoice_image', transport)
    second_db = Mock()
    second_db.get_bind.return_value.dialect.name = 'postgresql'
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(call)
        try:
            assert entered.wait(5)
            result = call(second_db)
            assert result['status'] == 'in_progress' and result['reused']
        finally:
            release.set()
        assert future.result(timeout=5)['reason'] == 'timeout'
    transport.assert_called_once()
    reserve.assert_called_once()
    second_db.commit.assert_not_called()


def test_unapproved_source_never_reserves_or_dispatches(request_fixture, monkeypatch):
    call, db, _, _, prepare, reserve = request_fixture
    prepare.side_effect = HTTPException(403, 'image_not_approved')
    generate = Mock()
    monkeypatch.setattr(vision, 'compare_invoice_image', generate)
    with pytest.raises(HTTPException) as error:
        call()
    assert error.value.detail == 'image_not_approved'
    reserve.assert_not_called()
    db.commit.assert_not_called()
    generate.assert_not_called()


def test_expired_reservation_is_reported_without_redispatch(request_fixture, monkeypatch):
    call, db, run, _, _, reserve = request_fixture
    transport = Mock(side_effect=RuntimeError('worker interrupted after reservation'))
    monkeypatch.setattr(vision, 'compare_invoice_image', transport)
    with pytest.raises(RuntimeError, match='worker interrupted'):
        call()
    assert db.commit.call_count == 1
    key, attempt = next(iter(vision._attempts(run).items()))
    assert attempt['status'] == 'in_progress'
    expired = datetime.now(timezone.utc) - timedelta(minutes=2)
    vision._save_attempt(run, key, {**attempt, 'reserved_at': expired.isoformat()})

    result = call()
    assert (result['status'], result['reason'], result['reused']) == ('deferred', 'dispatch_unconfirmed', True)
    assert db.commit.call_count == 1
    reserve.assert_called_once()
    transport.assert_called_once()


def test_target_changed_after_reservation_does_not_dispatch(request_fixture, monkeypatch):
    call, db, run, _, prepare, _ = request_fixture
    prepare.side_effect = [(run, 'png', b'original'), HTTPException(409, 'stale_invoice_items')]
    db.scalar.return_value = run
    generate = Mock()
    monkeypatch.setattr(vision, 'compare_invoice_image', generate)
    with pytest.raises(HTTPException) as error:
        call()
    assert error.value.detail == 'stale_invoice_items'
    assert next(iter(vision._attempts(run).values()))['status'] == 'skipped'
    generate.assert_not_called()


def test_cached_proposal_is_not_returned_after_approval_revoked(request_fixture, monkeypatch):
    call, _, _, _, prepare, _ = request_fixture
    generate = Mock(return_value={'status': 'completed', 'proposal': {'cells': []}})
    monkeypatch.setattr(vision, 'compare_invoice_image', generate)
    assert call()['status'] == 'completed'
    prepare.side_effect = HTTPException(403, 'image_not_approved')
    with pytest.raises(HTTPException) as error:
        call()
    assert error.value.detail == 'image_not_approved'
    generate.assert_called_once()


@pytest.mark.parametrize('reason,extra', [
    ('timeout', {}), ('rate_limit', {'http_status': 429, 'cooldown_seconds': 60}), ('invalid_json', {}),
    ('provider_error', {}),
])
def test_provider_failure_preserves_ocr_and_does_not_retry(request_fixture, monkeypatch, reason, extra):
    call, _, run, _, _, _ = request_fixture
    generate = Mock(return_value={'status': 'failed', 'reason': reason, **extra})
    monkeypatch.setattr(vision, 'compare_invoice_image', generate)
    first, second = call(), call()
    assert first['reason'] == reason and second['reused']
    assert 'proposal' not in first
    assert run.extracted_json['items'] == [ITEM]
    assert ('cooldown_until' in next(iter(vision._attempts(run).values()))) == bool(extra)
    generate.assert_called_once()


@pytest.mark.parametrize('lock,usage,reason', [
    (False, (0, 0, False, False), 'request_in_progress'),
    (True, (5, 5, False, False), 'rate_limit'),
    (True, (0, 20, False, False), 'rate_limit'),
    (True, (0, 0, True, False), 'rate_limit'),
    (True, (0, 0, False, True), 'request_in_progress'),
    (True, (0, 0, False, False), None),
])
def test_project_budget_respects_shared_lock_counts_and_cooldown(lock, usage, reason):
    db = Mock()
    db.scalar.return_value = lock
    db.execute.return_value.one.return_value = usage
    settings = SimpleNamespace(gemini_requests_per_minute=5, gemini_requests_per_day=20)
    assert vision._reserve_project(db, settings, datetime.now(timezone.utc)) == reason


def test_save_checks_revision_row_identity_and_selected_value(monkeypatch):
    invoice = SimpleNamespace(id=1, document_type='bill', validation_status='needs_review',
                              approval_status='draft', updated_at=None,
                              source_file=SimpleNamespace(checksum_sha256='digest'))
    row = SimpleNamespace(id=5, **ITEM)
    run = SimpleNamespace(id=7, status='completed', extracted_json=source_result())
    revision = vision.vision_revision(invoice, run, [row])
    request_key = 'a' * 64
    vision._save_attempt(run, request_key, {
        'extraction_run_id': run.id, 'status': 'completed', 'revision': revision, 'fields': [FIELD],
        'proposal': {'cells': [{'field': FIELD, 'value': {'value': 'Thùng', 'evidence': '10 Thùng'}}]},
    })
    selection = vision.InvoiceVisionSelection(request_key=request_key, revision=revision, fields=[FIELD])
    db = Mock()
    db.scalar.return_value = run
    monkeypatch.setattr(vision, 'vision_rows', lambda *_: [row])
    vision.validate_vision_selection(db, invoice, selection, [SimpleNamespace(unit='Thùng')])
    assert row.unit is None
    with pytest.raises(HTTPException) as wrong_value:
        vision.validate_vision_selection(db, invoice, selection, [SimpleNamespace(unit='Hộp')])
    assert wrong_value.value.detail == 'vision_selection_changed'
    row.id = 6
    with pytest.raises(HTTPException) as stale_row:
        vision.validate_vision_selection(db, invoice, selection, [SimpleNamespace(unit='Thùng')])
    assert stale_row.value.detail == 'vision_revision_changed'
    db.commit.assert_not_called()


@pytest.mark.parametrize('replacement', [
    None,
    [{'field': FIELD, 'evidence_state': 'conflict'}],
    [{'field': FIELD, 'line_no': '1', 'evidence_state': 'conflict'}],
    [{'field': 'items[2].unit', 'line_no': 2, 'evidence_state': 'conflict'}],
    [{'field': FIELD, 'line_no': 2, 'evidence_state': 'conflict'}],
    [None],
    {'field': FIELD},
], ids=['valid', 'missing-line', 'string-line', 'removed-line', 'inconsistent-line', 'invalid-entry', 'invalid-container'])
def test_detail_checks_local_approval_without_dispatching(monkeypatch, replacement):
    invoice = SimpleNamespace(id=1, document_type='bill', approval_status='draft',
                              validation_status='needs_review', updated_at=None,
                              source_file=SimpleNamespace(checksum_sha256='digest'))
    run = SimpleNamespace(id=7, status='completed', extracted_json=source_result())
    if replacement is not None:
        run.extracted_json['_ocr']['vision_assistance']['targets'] = replacement
    db = Mock()
    db.get_bind.return_value.dialect.name = 'postgresql'
    settings = SimpleNamespace(gemini_vision_enabled=True, gemini_enabled=False)
    read_source = Mock(return_value=('png', b'original'))
    preflight = Mock(return_value=(None, {'reason': 'image_policy_unavailable'}))
    dispatch = Mock()
    monkeypatch.setattr(vision, '_read_source', read_source)
    monkeypatch.setattr(vision, 'vision_image_access', preflight)
    monkeypatch.setattr(vision, 'compare_invoice_image', dispatch)
    rows = [SimpleNamespace(id=5, **ITEM)]
    def detail(editable):
        return vision.vision_detail(db, invoice, run, rows, editable=editable,
                                    settings=settings, storage_root=lambda: None)
    assert detail(False) is None
    read_source.assert_not_called()
    result = detail(True)
    if replacement is None:
        assert result['status'] == 'image_not_approved'
        assert result['targets'] == [{'field': FIELD, 'line_no': 1, 'item_id': 5, 'evidence_state': 'conflict'}]
    else:
        assert result['status'] == 'stale'
        assert result['targets'] == []
        read_source.assert_not_called()
        preflight.assert_not_called()
        with pytest.raises(HTTPException) as invalid:
            vision._validate_targets(run.extracted_json, [ITEM], [FIELD])
        assert invalid.value.detail == 'vision_targets_changed'
    assert result['latest'] is None
    dispatch.assert_not_called()
