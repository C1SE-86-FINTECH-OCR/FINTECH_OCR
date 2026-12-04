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
    request = vision.InvoiceVisionRequest(extraction_run_id=7, fields=[FIELD], image_transfer_confirmed=True)

    def call(session=db, *, image_transfer_confirmed=True):
        body = request.model_copy(update={'image_transfer_confirmed': image_transfer_confirmed})
        return vision.request_invoice_vision(session, body, settings=settings, storage_root=tmp_path,
                                             load_invoice=lambda: invoice, user_id=1)
    return call, db, run, invoice, prepare, reserve


def test_automatic_policy_rejects_legacy_attestation_mode():
    settings = SimpleNamespace(gemini_vision_system_policy_enabled=True,
                               gemini_vision_sharing_mode='user_attestation')
    assert vision.vision_system_policy_blocker(settings) == 'system_sharing_mode_mismatch'
    assert not vision.vision_uses_system_policy(settings)


def test_system_policy_records_authority_without_user_attestation(request_fixture, monkeypatch):
    _, db, run, invoice, _, _ = request_fixture
    dispatch = Mock(return_value={'status': 'failed', 'reason': 'timeout'})
    monkeypatch.setattr(vision, 'compare_invoice_image', dispatch)
    request = vision.InvoiceVisionRequest(extraction_run_id=run.id, fields=[FIELD])
    result = vision.request_invoice_vision(db, request, settings=SimpleNamespace(
        gemini_vision_enabled=True, gemini_enabled=False, gemini_vision_system_policy_enabled=True,
        gemini_vision_sharing_mode='admin_approval', gemini_vision_model='gemini-3.1-flash-lite'),
        storage_root=None, load_invoice=lambda: invoice, user_id=1)
    entry = vision._attempts(run)[result['request_key']]
    assert entry['sharing_authority'] == 'system_policy'
    assert 'image_transfer_confirmed' not in entry
    dispatch.assert_called_once()


def test_vision_requires_explicit_image_transfer_consent(request_fixture, monkeypatch):
    call, db, _, _, prepare, reserve = request_fixture
    transport = Mock()
    monkeypatch.setattr(vision, 'compare_invoice_image', transport)
    with pytest.raises(HTTPException) as error:
        call(image_transfer_confirmed=False)
    assert error.value.detail == 'vision_image_consent_required'
    prepare.assert_not_called()
    reserve.assert_not_called()
    transport.assert_not_called()
    db.commit.assert_not_called()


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
    assert generate.call_args.kwargs['source_hints'] == {FIELD: [[0.2, 0.2, 0.6, 0.6]]}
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
    generate = Mock(return_value={'status': 'completed', 'proposal': {'cells': [
        {'field': FIELD, 'value': {'value': 'Thùng', 'evidence': '10 Thùng'}},
    ]}})
    monkeypatch.setattr(vision, 'compare_invoice_image', generate)
    assert call()['status'] == 'completed'
    prepare.side_effect = HTTPException(403, 'image_not_approved')
    with pytest.raises(HTTPException) as error:
        call()
    assert error.value.detail == 'image_not_approved'
    generate.assert_called_once()


def test_proposal_normalizes_printed_values_and_does_not_infer_missing_cells():
    cells = [
        ('invoice_date', '25/11/2026'), ('total_amount', '190.000'),
        ('items[2].unit_price', '95.000'), ('items[2].quantity', None),
        ('items[3].unit_price', '60.000'), ('items[3].amount', '1,,200'),
    ]
    outcome = {'status': 'completed', 'proposal': {'cells': [
        {'field': key, 'value': {'value': literal, 'evidence': literal} if literal else None}
        for key, literal in cells
    ]}}
    result = vision._validate_proposal(outcome, [
        {'line_no': 2, 'amount': 190000}, {'line_no': 3, 'quantity': 2, 'amount': 100000},
    ])
    assert [cell.get('normalized_value') for cell in result['proposal']['cells']] == [
        '2026-11-25', '190000', '95000', None, None, None,
    ]
    assert all(cell['value'] is None for cell in result['proposal']['cells'][3:])
    assert vision._normalize_proposal_value('invoice_date', '31/02/2026') is None
    assert vision._normalize_proposal_value('quantity', '1,000') is None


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


def test_project_budget_uses_configured_limits_above_previous_caps():
    from app.core import Settings

    settings = Settings(_env_file=None, gemini_requests_per_minute=12, gemini_requests_per_day=100)
    db = Mock()
    db.scalar.return_value = True
    db.execute.return_value.one.side_effect = [(11, 99, False, False), (12, 99, False, False),
                                               (0, 100, False, False)]
    now = datetime.now(timezone.utc)
    assert [vision._reserve_project(db, settings, now) for _ in range(3)] == [None, 'rate_limit', 'rate_limit']


@pytest.mark.parametrize('second_result', [None, 'rate_limit'])
def test_busy_request_waits_without_db_locks_and_rechecks_budget(monkeypatch, second_result):
    db = Mock()
    prepare = Mock(return_value=(('run', 'revision', 'key', 'digest'), None))
    reserve = Mock(side_effect=['request_in_progress', second_result])
    pause = Mock(side_effect=lambda _: db.rollback.assert_called_once())
    monkeypatch.setattr(vision, '_reserve_project', reserve)
    monkeypatch.setattr(vision, 'sleep', pause)
    slot, response = vision._await_project_slot(db, prepare, SimpleNamespace(gemini_vision_queue_wait_seconds=3))
    assert prepare.call_count == reserve.call_count == 2
    pause.assert_called_once()
    if second_result:
        assert slot is None and response['reason'] == 'rate_limit'
        db.rollback.assert_called()
    else:
        assert slot[:4] == ('run', 'revision', 'key', 'digest') and response is None


def test_quota_exhaustion_does_not_wait(monkeypatch):
    pause = Mock()
    monkeypatch.setattr(vision, 'sleep', pause)
    monkeypatch.setattr(vision, '_reserve_project', Mock(return_value='rate_limit'))
    slot, response = vision._await_project_slot(Mock(), lambda: ((), None),
                                                SimpleNamespace(gemini_vision_queue_wait_seconds=3))
    assert slot is None and response['reason'] == 'rate_limit'
    pause.assert_not_called()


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


def test_document_proposal_requires_unchanged_snapshot_and_matching_save_value(monkeypatch):
    field = 'total_amount'
    original = source_result()
    original[field] = None
    metadata = original['_ocr']
    metadata['retail']['fields'] = {'payable_amount': {
        'state': 'unreadable', 'evidence': [{'lines': ['Amount due: I00']}]}}
    metadata['evidence']['pages'][0]['boxes'] = [{
        'text': 'Amount due: I00', 'polygon': [[5, 65], [80, 65], [80, 80], [5, 80]],
    }]
    metadata['vision_assistance'] = vision.assess_vision_assistance(original, original['items'], metadata)
    run = SimpleNamespace(id=7, status='completed', extracted_json=original)
    invoice = SimpleNamespace(id=1, updated_at=None, document_type='bill', total_amount=None,
                              approval_status='draft', validation_status='needs_review',
                              source_file=SimpleNamespace(checksum_sha256='digest'))
    row = SimpleNamespace(id=5, **ITEM)
    monkeypatch.setattr(vision, 'vision_rows', lambda *_: [row])
    revision = vision.vision_revision(invoice, run, [row])
    request_key = 'a' * 64
    vision._save_attempt(run, request_key, {
        'extraction_run_id': run.id, 'status': 'completed', 'revision': revision, 'fields': [field],
        'proposal': {'cells': [{'field': field, 'normalized_value': '100',
                               'value': {'value': '100', 'evidence': 'Amount due: 100'}}]},
    })
    selection = vision.InvoiceVisionSelection(request_key=request_key, revision=revision, fields=[field])
    db = Mock()
    db.scalar.return_value = run

    vision.validate_vision_selection(db, invoice, selection, None, changes={field: '100.00'})
    assert invoice.total_amount is None
    with pytest.raises(HTTPException, match='vision_selection_changed'):
        vision.validate_vision_selection(db, invoice, selection, None, changes={field: '101'})
    invoice.total_amount = 150
    with pytest.raises(HTTPException, match='vision_targets_changed'):
        vision.validate_vision_selection(db, invoice, selection, None, changes={field: '100'})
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
    assert detail(False)['review_status'] == 'not_editable'
    read_source.assert_not_called()
    result = detail(True)
    if replacement is None:
        assert result['status'] == 'image_not_approved'
        assert result['targets'] == [{'field': FIELD, 'line_no': 1, 'item_id': 5, 'evidence_state': 'conflict'}]
    else:
        assert result['status'] == 'stale'
        assert result['targets'] == []
        assert result['review_status'] == 'image_not_approved'
        with pytest.raises(HTTPException) as invalid:
            vision._validate_targets(run.extracted_json, [ITEM], [FIELD])
        assert invalid.value.detail == 'vision_targets_changed'
    assert result['latest'] is None
    dispatch.assert_not_called()


def test_review_without_targets_reuses_request_and_preserves_ocr(request_fixture, monkeypatch):
    _, db, run, invoice, _, reserve = request_fixture
    run.extracted_json['_ocr']['vision_assistance']['targets'] = []
    original = deepcopy(run.extracted_json)
    revision = 'a' * 64
    request = vision.InvoiceVisionRequest(extraction_run_id=run.id, mode='review',
                                          revision=revision, image_transfer_confirmed=True)
    def entry(field, value, evidence, state='observed'):
        return {'field': field, 'state': state, 'value': {'value': value, 'evidence': evidence} if value else None}
    generate = Mock(return_value={'status': 'completed', 'proposal': {'cells': [
        entry('items[1].unit', 'box', 'Test item 10 box'),
        entry('new_items[1].description', 'Test item', 'Test item'),
        entry('new_items[2].description', 'Tea', 'Tea 2 100 150'),
        entry('new_items[2].quantity', '2', 'Tea 2 100 150'),
        entry('new_items[2].unit_price', '100', 'Tea 2 100 150'),
        entry('new_items[2].amount', '150', 'Tea 2 100 150'),
        entry('vat_amount', None, None, 'not_applicable'),
    ]}})
    monkeypatch.setattr(vision, 'compare_invoice_image', generate)
    def call():
        return vision.request_invoice_vision(db, request, settings=SimpleNamespace(
            gemini_vision_enabled=True, gemini_enabled=False, gemini_vision_model='model'),
            storage_root=None, load_invoice=lambda: invoice, user_id=1, get_revision=lambda *_: revision)
    first, second = call(), call()
    assert second['reused'] and second['proposal'] == first['proposal']
    proposal = first['proposal']
    assert proposal['unresolved'] == [{'field': 'vat_amount', 'state': 'not_applicable'}]
    assert proposal['warnings'] == ['line_arithmetic_conflict']
    assert [row['position'] for row in proposal['new_rows']] == [2]
    assert proposal['new_rows'][0]['values']['amount'] == '150'
    assert proposal['cells'][0]['field'] == 'items[1].unit'
    assert run.extracted_json['items'] == original['items']
    generate.assert_called_once()
    reserve.assert_called_once()


@pytest.mark.parametrize('pages', [None, [1, 2]], ids=['image', 'pdf'])
@pytest.mark.parametrize('include_valid', [True, False])
def test_review_rejects_out_of_scope_cells_without_losing_independent_evidence(pages, include_valid):
    def cell(field, value):
        return {'field': field, 'state': 'observed', 'value': {'value': value, 'evidence': value},
                **({'source_page': 2} if pages else {})}

    cells = [
        cell('items[3].description', 'Missing local row'),
        cell('@upload-review-v1', 'Internal marker'),
        cell('seller_name', 'First name'),
        cell('seller_name', 'Second name'),
    ]
    if include_valid:
        cells.append(cell('invoice_number', 'AB0123'))
    proposal = {'cells': cells, **({'reviewed_pages': pages} if pages else {})}
    snapshot = {'items': [], 'fields': {}}
    result = vision._validate_review({'status': 'completed', 'proposal': proposal}, snapshot,
                                     compare_existing=True)

    assert result['review_scope_diagnostics'] == {'outside_snapshot': 2, 'duplicate': 2}
    if include_valid:
        assert result['status'] == 'completed'
        assert [entry['field'] for entry in result['proposal']['cells']] == ['invoice_number']
        assert result['proposal'].get('reviewed_pages') == pages
        assert result['proposal']['new_rows'] == []
    else:
        assert result['status'] == 'failed' and result['reason'] == 'out_of_scope'
        assert 'proposal' not in result
        failed_attempt = {**result, 'mode': 'review', 'request_key': 'failed-out-of-scope'}
        assert not vision._retryable_review_chain({failed_attempt['request_key']: failed_attempt}, failed_attempt)
    assert snapshot == {'items': [], 'fields': {}}


def test_ruled_table_review_links_cell_evidence_and_reports_only_counts():
    def cell(line, key, value, evidence, **extra):
        return {'field': f'new_items[{line}].{key}', 'state': 'observed',
                'value': {'value': value, 'evidence': evidence}, **extra}

    cells = [
        cell(1, 'description', 'Tea', 'Tea', row_evidence='| Tea | box | 2 | 100 | 190 |'),
        cell(1, 'unit', 'box', 'box'), cell(1, 'quantity', '2', '2'),
        cell(1, 'unit_price', '100', '100'), cell(1, 'amount', '190', '190'),
        cell(2, 'description', 'Cookie', 'Cookie', row_evidence='| Cookie | 3 | 400 |'),
        cell(2, 'quantity', '3', None), cell(2, 'unit_price', '4??', '4??'),
        cell(2, 'amount', '700', '700'),
        cell(3, 'description', 'Milk', 'Milk', row_evidence='| Milk | 2 |'),
        cell(3, 'quantity', '2', '20'),
        {'field': 'new_items[3].unit', 'state': 'unreadable', 'value': None},
    ]
    outcome = vision._validate_review({'status': 'completed', 'proposal': {'cells': cells}},
                                      {'fields': {}, 'items': []})
    proposal = outcome['proposal']
    first, second, third = proposal['new_rows']
    assert first['values'] == {'description': 'Tea', 'unit': 'box', 'quantity': '2',
                               'unit_price': '100', 'amount': '190'}
    assert second['values'] == dict.fromkeys(('unit', 'quantity', 'unit_price', 'amount')) | {'description': 'Cookie'}
    assert third['values']['quantity'] is None
    assert proposal['warnings'] == ['line_arithmetic_conflict']
    assert 'row_evidence' not in str(proposal) and '| Tea |' not in str(proposal)
    assert outcome['line_item_diagnostics'] == {
        'unit': {'model_missing': 2}, 'quantity': {'evidence_missing': 1, 'evidence_mismatch': 1},
        'unit_price': {'normalization_failed': 1, 'model_missing': 1},
        'amount': {'evidence_mismatch': 1, 'model_missing': 1},
    }


def test_review_save_validates_appended_rows_and_financial_fields():
    from app.main import InvoiceItemInput

    fresh_row = {'description': 'Tea', 'unit': 'bag', 'quantity': '2', 'unit_price': '100', 'amount': '150'}
    proposal = {'proposal': {
        'cells': [{'field': 'discount_amount', 'normalized_value': '50'}],
        'new_rows': [{'field': 'new_items[2]', 'values': fresh_row}],
    }}
    existing = SimpleNamespace(**ITEM)
    old_item = InvoiceItemInput(**{key: value for key, value in ITEM.items() if key != 'line_no'})
    fields = ['discount_amount', 'new_items[2]']
    rows = [existing]
    items = [old_item, InvoiceItemInput(**fresh_row)]
    vision._validate_review_selection(proposal, fields, rows, items, None, {'discount_amount': '50'}, {})
    with pytest.raises(HTTPException, match='vision_selection_changed'):
        vision._validate_review_selection(proposal, fields, rows, items, None, {'discount_amount': '50'},
                                          {'discount_amount': '10'})
    with pytest.raises(HTTPException, match='vision_selection_changed'):
        vision._validate_review_selection(proposal, fields, rows, [old_item, old_item], None,
                                          {'discount_amount': '50'}, {})
    assert vision._review_warnings(
        dict(subtotal='1000', vat_rate='10', vat_amount='80', discount_amount='0', total_amount='900'), [],
    ) == ['vat_arithmetic_conflict', 'total_arithmetic_conflict']


@pytest.mark.parametrize('failure,expected', [
    ({'status': 'failed', 'http_status': 503}, 2),
    ({'status': 'failed', 'reason': 'timeout'}, 2),
    ({'status': 'failed', 'reason': 'rate_limit', 'cooldown_seconds': 60}, 1),
])
def test_automatic_review_retry_reserves_another_slot(request_fixture, monkeypatch, failure, expected):
    _, db, run, invoice, _, reserve = request_fixture
    db.scalar.return_value = None
    revision = 'a' * 64
    request = vision.InvoiceVisionRequest(extraction_run_id=run.id, mode='review',
                                          revision=revision, image_transfer_confirmed=True)
    generate = Mock(side_effect=[failure, {'status': 'completed', 'proposal': {'cells': []}}])
    monkeypatch.setattr(vision, 'compare_invoice_image', generate)
    monkeypatch.setattr(vision, 'sleep', Mock())
    result = vision.request_invoice_vision(db, request, settings=SimpleNamespace(
        gemini_vision_enabled=True, gemini_enabled=False, gemini_vision_model='model'),
        storage_root=None, load_invoice=lambda: invoice, user_id=1, get_revision=lambda *_: revision,
        automatic=True)
    assert generate.call_count == reserve.call_count == len(vision._attempts(run)) == expected
    assert result['status'] == ('completed' if expected == 2 else 'failed')


@pytest.mark.parametrize('outcomes,usage,expected', [
    (['ok'], (0, 0), ['primary']),
    ([503, 503, 'ok'], (0, 0), ['primary', 'primary', 'gemini-3.8-flash']),
    ([503, 'stream_error', 'ok'], (0, 0), ['primary', 'primary', 'gemini-3.5-flash-lite']),
    (['timeout', 'timeout', 503], (0, 0), ['primary', 'primary', 'gemini-3.8-flash']),
    ([400], (0, 0), ['primary']),
    ([503, 400], (0, 0), ['primary', 'primary']),
    ([429], (0, 0), ['primary']),
    ([503, 503], (2, 0), ['primary', 'primary']),
    ([503, 503], None, ['primary', 'primary']),
])
@pytest.mark.parametrize('fallback_model', ['gemini-3.8-flash', 'gemini-2.5-flash-lite',
                                            'gemini-3.5-flash-lite'])
def test_automatic_multimodel_transport_and_replay(request_fixture, monkeypatch, caplog, outcomes, usage, expected,
                                                 fallback_model):
    _, db, run, invoice, _, reserve = request_fixture
    db.scalar.return_value = None
    db.execute.return_value.one.return_value = usage
    if usage is None:
        reserve.side_effect = [None, None, 'rate_limit']
    revision = 'a' * 64
    body = vision.InvoiceVisionRequest(extraction_run_id=run.id, mode='review', revision=revision,
                                      image_transfer_confirmed=True)
    def outcome(value):
        if value == 'ok':
            return {'status': 'completed', 'proposal': {'cells': []}}
        if value == 'timeout':
            return {'status': 'failed', 'reason': 'timeout'}
        if value == 'stream_error':
            return {'status': 'failed', 'reason': 'provider_error', 'transport_stage': 'response_stream'}
        return {'status': 'failed', 'http_status': value, 'reason': 'rate_limit' if value == 429 else 'provider_error',
                **({'cooldown_seconds': 1} if value == 429 else {})}
    transport = Mock(side_effect=list(map(outcome, outcomes)))
    monkeypatch.setattr(vision, 'compare_invoice_image', transport)
    monkeypatch.setattr(vision, 'sleep', Mock())
    dispatch_stages = []
    def call():
        return vision.request_invoice_vision(db, body, settings=SimpleNamespace(
            gemini_vision_enabled=True, gemini_enabled=False, gemini_vision_model='primary',
            gemini_vision_fallback_model=fallback_model, gemini_vision_fallback_requests_per_minute=2,
            gemini_vision_fallback_requests_per_day=5),
            storage_root=None, load_invoice=lambda: invoice, user_id=1, get_revision=lambda *_: revision,
            automatic=True, on_dispatch=lambda attempt: dispatch_stages.append(attempt.get('stage', 'primary')))
    with caplog.at_level('INFO', logger='app.gemini_vision'):
        first = call()
    blocked = usage is None or usage[0] >= 2
    assert call()['reused']
    expected_models = [fallback_model if model in ('gemini-3.8-flash', 'gemini-2.5-flash-lite',
                                                   'gemini-3.5-flash-lite') else model
                       for model in expected]
    assert [entry.kwargs.get('model', 'primary') for entry in transport.call_args_list] == expected_models
    assert len(vision._attempts(run)) == len(expected)
    expected_stages = ['primary', *(['primary_retry'] if len(expected) >= 2 else []),
                       *(['model_fallback'] if len(expected) == 3 else [])]
    assert dispatch_stages == expected_stages
    assert reserve.call_count == len(expected) + int(blocked)
    assert first['status'] == ('deferred' if blocked else 'completed' if outcomes[-1] == 'ok' else 'failed')
    if len(expected) == 3:
        assert first['model'] == fallback_model
        assert 'attempt=2 retry_count=1' in caplog.text and 'fallback=selected' in caplog.text
        assert f'model={fallback_model} attempt=3 retry_count=2' in caplog.text
        assert 'fallback=attempted' in caplog.text
    if blocked:
        assert 'fallback=blocked' in caplog.text
        if outcomes[:2] == [503, 503]:
            assert first['fallback_status'] == 'blocked' and first['stage'] == 'model_fallback'
    assert 'Test item' not in caplog.text and invoice.source_file.checksum_sha256 not in caplog.text


def test_retry_chain_finds_transient_parent_and_limits_manual_retry_to_once():
    original = {'request_key': 'original', 'mode': 'review', 'status': 'failed',
                'http_status': 503, 'origin': 'upload'}
    retry = {'request_key': 'retry', 'retry_of': 'original', 'mode': 'review',
             'status': 'failed', 'reason': 'provider_error', 'transport_stage': 'response_stream',
             'origin': 'upload'}
    fallback = {'request_key': 'fallback', 'retry_of': 'retry', 'mode': 'review',
                'status': 'failed', 'reason': 'provider_error', 'transport_stage': 'response_stream',
                'origin': 'upload'}
    attempts = {entry['request_key']: entry for entry in (original, retry, fallback)}
    assert vision._retryable_review_chain(attempts, fallback)

    final_quota = {**fallback, 'request_key': 'final-quota', 'http_status': 429, 'reason': 'rate_limit'}
    attempts[final_quota['request_key']] = final_quota
    assert not vision._retryable_review_chain(attempts, final_quota)

    manual = {**fallback, 'request_key': 'manual', 'origin': 'retry', 'retry_of': 'fallback'}
    attempts[manual['request_key']] = manual
    assert not vision._retryable_review_chain(attempts, manual)


def test_manual_retry_runs_one_primary_retry_then_fallback_and_replay_returns_final_result(request_fixture,
                                                                                          monkeypatch):
    _, db, run, invoice, _, reserve = request_fixture
    db.scalar.return_value = None
    db.execute.return_value.one.return_value = (0, 0)
    original_fields = deepcopy(run.extracted_json['items'])
    parent = 'b' * 64
    revision = 'a' * 64
    vision._save_attempt(run, parent, {
        'request_key': parent, 'mode': 'review', 'status': 'failed', 'http_status': 503,
        'origin': 'upload', 'revision': revision,
        'reserved_at': datetime.now(timezone.utc).isoformat(),
    })
    outcomes = [
        {'status': 'failed', 'reason': 'provider_error', 'transport_stage': 'response_stream'},
        {'status': 'failed', 'http_status': 503, 'reason': 'provider_error'},
        {'status': 'completed', 'proposal': {'cells': []}},
    ]
    dispatch = Mock(side_effect=outcomes)
    monkeypatch.setattr(vision, 'compare_invoice_image', dispatch)
    monkeypatch.setattr(vision, 'sleep', Mock())
    request = vision.InvoiceVisionRequest(extraction_run_id=run.id, mode='review', revision=revision,
                                          retry_request_key=parent, image_transfer_confirmed=True)
    settings = SimpleNamespace(
        gemini_vision_enabled=True, gemini_enabled=False, gemini_vision_model='gemini-3.1-flash-lite',
        gemini_vision_fallback_model='gemini-3.5-flash-lite',
        gemini_vision_fallback_requests_per_minute=2, gemini_vision_fallback_requests_per_day=5,
    )

    def call():
        return vision.request_invoice_vision(
            db, request, settings=settings, storage_root=None, load_invoice=lambda: invoice,
            user_id=1, get_revision=lambda *_: revision,
        )

    result, replay = call(), call()
    assert result['status'] == replay['status'] == 'completed'
    assert result['model'] == replay['model'] == 'gemini-3.5-flash-lite'
    assert replay['reused'] is True
    assert dispatch.call_count == reserve.call_count == 3
    assert len(vision._attempts(run)) == 4
    assert run.extracted_json['items'] == original_fields
    assert not vision._retryable_review_chain(vision._attempts(run), replay)


@pytest.mark.parametrize('outcome', [
    {'status': 'failed', 'http_status': 400, 'reason': 'provider_error'},
    {'status': 'failed', 'http_status': 401, 'reason': 'provider_error'},
    {'status': 'failed', 'http_status': 403, 'reason': 'provider_error'},
    {'status': 'failed', 'http_status': 429, 'reason': 'rate_limit'},
    {'status': 'failed', 'reason': 'provider_error', 'transport_stage': 'client_creation'},
])
def test_nontransient_or_configuration_failures_do_not_retry_or_fallback(outcome):
    assert not vision._temporary_vision_failure(outcome)


@pytest.mark.parametrize('status', [429, 503])
def test_vision_response_exposes_safe_http_and_transport_diagnostics(status):
    result = vision._response({'status': 'failed', 'http_status': status, 'transport_stage': 'response_stream'})
    assert result == {'status': 'failed', 'http_status': status, 'transport_stage': 'response_stream', 'reused': False}


@pytest.mark.parametrize('details,allowed', [
    ({'http_status': 503}, True),
    ({'http_status': 429}, False),
    ({'reason': 'out_of_scope', 'origin': 'upload', 'fields': ['@upload-review-v1']}, True),
    ({'reason': 'out_of_scope', 'origin': 'upload', 'fields': ['@upload-review-v1'],
      'review_scope_diagnostics': {'outside_snapshot': 1}}, False),
    ({'reason': 'out_of_scope', 'origin': 'upload', 'fields': ['@upload-review-v1'],
      'review_validator_version': 2}, False),
])
def test_manual_retry_has_new_key_and_reuses_only_its_own_attempt(request_fixture, monkeypatch, details, allowed):
    _, db, run, invoice, _, reserve = request_fixture
    revision, parent = 'a' * 64, 'b' * 64
    failure = {'mode': 'review', 'status': 'failed', 'request_key': parent,
               'revision': revision, 'reserved_at': datetime.now(timezone.utc).isoformat(), **details}
    vision._save_attempt(run, parent, failure)
    dispatch = Mock(return_value={'status': 'completed', 'proposal': {'cells': []}})
    monkeypatch.setattr(vision, 'compare_invoice_image', dispatch)
    body = vision.InvoiceVisionRequest(extraction_run_id=run.id, mode='review', revision=revision,
                                      retry_request_key=parent, image_transfer_confirmed=True)
    def call():
        return vision.request_invoice_vision(db, body, settings=SimpleNamespace(
            gemini_vision_enabled=True, gemini_enabled=False, gemini_vision_model='model'),
            storage_root=None, load_invoice=lambda: invoice, user_id=1, get_revision=lambda *_: revision)
    if not allowed:
        with pytest.raises(HTTPException, match='vision_retry_not_available'):
            call()
        dispatch.assert_not_called()
        reserve.assert_not_called()
        return
    first, repeated = call(), call()
    assert first['request_key'] != parent and not first['reused'] and repeated['reused']
    assert repeated['request_key'] == first['request_key']
    assert vision._attempts(run)[parent] == failure
    assert vision._attempts(run)[first['request_key']]['retry_of'] == parent
    assert vision._attempts(run)[first['request_key']]['review_validator_version'] == 2
    dispatch.assert_called_once()
    reserve.assert_called_once()


def test_automatic_review_allows_same_digest_on_new_run_and_reuses_same_run(request_fixture, monkeypatch):
    _, db, run, invoice, prepare, reserve = request_fixture
    # Legacy audit records from cancelled uploads must no longer block Vision.
    db.scalar.return_value = 1
    revision = 'a' * 64
    dispatch = Mock(side_effect=lambda *args, **kwargs: {'status': 'completed', 'proposal': {'cells': []}})
    monkeypatch.setattr(vision, 'compare_invoice_image', dispatch)
    body = vision.InvoiceVisionRequest(extraction_run_id=run.id, mode='review', revision=revision,
                                      image_transfer_confirmed=True)
    def call(request):
        return vision.request_invoice_vision(db, request, settings=SimpleNamespace(
            gemini_vision_enabled=True, gemini_enabled=False, gemini_vision_model='model'),
            storage_root=None, load_invoice=lambda: invoice, user_id=1, get_revision=lambda *_: revision,
            automatic=True)

    first = call(body)
    next_run = SimpleNamespace(id=8, extracted_json=source_result())
    prepare.return_value = (next_run, 'png', b'original')
    next_body = body.model_copy(update={'extraction_run_id': next_run.id})
    second, repeated = call(next_body), call(next_body)
    assert first['status'] == second['status'] == 'completed'
    assert first['request_key'] != second['request_key']
    assert second['reused'] is False
    assert repeated['reused'] is True and repeated['request_key'] == second['request_key']
    assert dispatch.call_count == reserve.call_count == 2
