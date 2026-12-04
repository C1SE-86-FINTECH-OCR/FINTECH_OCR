"""Unit tests for Vision using synthetic bytes and a mocked Gemini transport."""
from base64 import urlsafe_b64decode
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import socket
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
from PIL import Image
from pydantic import SecretStr
import pytest

from app import ocr_llm
from app.ocr_free_tier import load_approved_documents


@pytest.fixture
def comparison(tmp_path, monkeypatch):
    with Image.new('RGB', (12, 12), 'white') as image:
        buffer = BytesIO()
        image.save(buffer, format='PNG')
    data = buffer.getvalue()
    grant = {
        'sha256': sha256(data).hexdigest(),
        'data_class': 'sample',
        'non_sensitive_confirmed': True,
        'image_transfer_approved': True,
        'approval_reference': 'unit-test-image-grant',
    }
    manifest = tmp_path / 'vision.json'
    manifest.write_text(json.dumps({'documents': [grant]}), encoding='utf-8')
    settings = SimpleNamespace(
        gemini_vision_enabled=True, gemini_vision_allow_image_transfer=True,
        gemini_vision_model='gemini-3.1-flash-lite', gemini_vision_manifest=str(manifest),
        gemini_api_key=SecretStr('mock-key'), gemini_free_tier_confirmed=True,
        gemini_billing_disabled_confirmed=True, gemini_paid_tier_confirmed=False,
        gemini_data_processing_approved=True, gemini_free_tier_reference='free-test',
        gemini_approval_reference='processing-test', gemini_max_output_tokens=1024,
        gemini_rate_limit_cooldown_seconds=60, gemini_requests_per_minute=5,
        gemini_requests_per_day=20,
        gemini_enabled=False, gemini_allow_external_transfer=False,
    )
    payload = dict.fromkeys(ocr_llm.VisionInvoice.model_fields)
    payload['seller_tax_code'] = {'value': '0123456789', 'evidence': 'MST: 0123456789'}
    payload['items'] = [{'description': None, 'quantity': None, 'unit_price': None,
                         'amount': {'value': '1.234,50'}}]
    generate = Mock(return_value=json.dumps(payload))
    monkeypatch.setattr(ocr_llm, '_provider', None)
    monkeypatch.setattr(ocr_llm, '_VISION_GATE', ocr_llm._GeminiRequestGate())
    monkeypatch.setattr(ocr_llm.GeminiProvider, '_generate_json', generate)
    return settings, data, grant, manifest, generate


def test_vision_sends_only_approved_image_and_preserves_literals(comparison):
    settings, data, grant, _, generate = comparison
    result = ocr_llm.compare_invoice_image(settings, data, 'png')

    assert result['status'] == 'completed'
    assert result['image_sha256'] == grant['sha256']
    assert result['proposal']['seller_tax_code']['value'] == '0123456789'
    assert result['proposal']['total_amount'] is None
    assert result['proposal']['items'][0]['amount']['value'] == '1.234,50'
    kwargs = generate.call_args.kwargs
    assert kwargs['model'] == 'gemini-3.1-flash-lite'
    assert kwargs['timeout_seconds'] == 20
    assert kwargs['options'].retry_options.attempts == 1
    assert kwargs['config'].response_mime_type == 'application/json'
    parts = kwargs['contents'][0].parts
    assert len(parts) == 2
    assert parts[1].inline_data.data == data
    assert parts[1].inline_data.mime_type == 'image/png'


def test_targeted_vision_batches_requested_cells_in_one_original_image_call(comparison):
    settings, data, _, _, generate = comparison
    fields = ['items[1].description', 'items[1].unit']
    cells = [{'field': fields[0], 'value': None},
             {'field': fields[1], 'value': {'value': 'Thùng', 'evidence': '10 Thùng'}}]
    generate.return_value = json.dumps({'cells': cells}, ensure_ascii=False)
    result = ocr_llm.compare_invoice_image(settings, data, 'png', targets=fields)
    assert result['status'] == 'completed' and result['proposal'] == {'cells': cells}
    generate.assert_called_once()
    parts = generate.call_args.kwargs['contents'][0].parts
    assert all(field in parts[0].text for field in fields)
    assert parts[1].inline_data.data == data


@pytest.fixture
def attested_document_comparison(comparison, tmp_path, monkeypatch):
    settings, *_ = comparison
    ancestor_git_markers = {parent / '.git' for parent in tmp_path.resolve().parents}
    real_exists = Path.exists
    monkeypatch.setattr(Path, 'exists', lambda path: path not in ancestor_git_markers and real_exists(path))
    settings.gemini_vision_sharing_mode = 'user_attestation'
    settings.gemini_policy_audit_dir = str(tmp_path / 'audit')
    return comparison


@pytest.mark.parametrize('reviewed_pages,expected', [([1, 2], 'completed'), ([1], 'failed')])
def test_pdf_reviews_all_original_text_and_scan_pages(attested_document_comparison, reviewed_pages, expected):
    import fitz

    settings, png, _, _, generate = attested_document_comparison
    settings.gemini_vision_allow_pdf_transfer = True
    with fitz.open() as document:
        document.new_page().insert_text((40, 40), 'Synthetic text page')
        page = document.new_page()
        page.insert_image(page.rect, stream=png)
        data = document.tobytes()
    context = {'user_id': 2, 'invoice_id': 4, 'document_type': 'bill', 'sharing_terms_version': 1}
    review = {'fields': {}, 'items': []}
    assert ocr_llm.compare_invoice_image(settings, data, 'pdf', review=review,
                                        scope_context=context)['reason'] == 'vision_document_scope_required'
    generate.assert_not_called()
    generate.return_value = json.dumps({'reviewed_pages': reviewed_pages, 'cells': [{
        'field': 'invoice_number', 'state': 'observed', 'source_page': 2,
        'value': {'value': 'DEMO-12', 'evidence': 'DEMO-12'},
    }]})
    result = ocr_llm.compare_invoice_image(settings, data, 'pdf', review=review,
                                          scope_context={**context, 'sharing_scope': 'pdf_original'})
    assert result['status'] == expected, result.get('reason')
    if expected == 'failed':
        assert result['reason'] == 'pdf_coverage_unconfirmed'
    parts = generate.call_args.kwargs['contents'][0].parts
    assert parts[1].inline_data.data == data and parts[1].inline_data.mime_type == 'application/pdf'


def test_xml_ai_receives_only_allowlisted_codes_never_xml_bytes(attested_document_comparison):
    settings, _, _, _, generate = attested_document_comparison
    settings.gemini_vision_allow_xml_review = True
    context = {'user_id': 2, 'invoice_id': 4, 'document_type': 'einvoice', 'sharing_terms_version': 1,
               'sharing_scope': 'xml_issue_summary'}
    generate.return_value = '{"checks":["xml_missing_header"]}'
    result = ocr_llm.compare_invoice_image(settings, b'<synthetic>private</synthetic>', 'xml',
        review={'xml_issues': ['xml_missing_header'], 'ignored': 'private'}, scope_context=context)
    assert result.get('proposal') == {'checks': ['xml_missing_header']}, result.get('reason')
    parts = generate.call_args.kwargs['contents'][0].parts
    assert len(parts) == 1 and json.loads(parts[0].text) == {'xml_issues': ['xml_missing_header']}
    generate.reset_mock()
    assert ocr_llm.compare_invoice_image(settings, b'<x/>', 'xml', review={'xml_issues': []},
                                        scope_context=context)['reason'] == 'xml_no_issues'
    generate.assert_not_called()


@pytest.fixture
def vision_scope(comparison, tmp_path, monkeypatch):
    settings, data, _, _, generate = comparison
    # Some developer machines track the entire home directory. Model an
    # outside-Git policy location without weakening the production path check.
    ancestor_git_markers = {parent / '.git' for parent in tmp_path.resolve().parents}
    real_exists = Path.exists
    monkeypatch.setattr(Path, 'exists', lambda path: path not in ancestor_git_markers and real_exists(path))
    policy_path = tmp_path / 'scope.json'
    settings.gemini_auto_policy_enabled = True
    settings.gemini_auto_policy_mode = 'approved_scope'
    settings.gemini_auto_policy_path = str(policy_path)
    settings.gemini_policy_audit_dir = str(tmp_path / 'audit')
    settings.gemini_vision_manifest = None
    policy = {'enabled': True, 'scope_id': 'mock-scope', 'description': 'Mock image scope',
              'scope_basis': 'administrator_authorized_uploads', 'user_ids': [3], 'file_types': ['png'],
              'data_class': 'authorized_invoice', 'external_transfer_approved': True,
              'sharing_authority_confirmed': True, 'free_tier_terms_accepted': True,
              'sensitivity': 'non_sensitive', 'approval_reference': 'mock-policy',
              'image_transfer_approved': True, 'vision_document_types': ['bill']}
    context = {'user_id': 3, 'invoice_id': 42, 'document_type': 'bill', 'storage_root': tmp_path / 'uploads'}
    field = 'items[1].description'
    generate.return_value = json.dumps({'cells': [{'field': field, 'value': {
        'value': 'Item', 'evidence': 'Item x 1',
    }}]})
    return settings, data, generate, policy_path, policy, context, field


@pytest.mark.parametrize('ext', ['png', 'pdf'])
def test_authorized_uploads_review_without_policy_or_per_file_attestation(attested_document_comparison, ext):
    import fitz
    settings, png, _, _, generate = attested_document_comparison
    settings.gemini_vision_authorized_uploads_only = True
    settings.gemini_vision_allow_pdf_transfer = True
    settings.gemini_vision_manifest = None
    settings.gemini_approval_reference = None
    settings.gemini_free_tier_reference = None
    data, response = png, {'cells': []}
    context = {'user_id': 2, 'invoice_id': 4, 'document_type': 'bill', 'sharing_scope': None}
    if ext == 'pdf':
        with fitz.open() as document:
            document.new_page()
            data = document.tobytes()
        response['reviewed_pages'] = [1]
        context['sharing_scope'] = 'pdf_original'
    generate.return_value = json.dumps(response)
    review = {'fields': {}, 'items': []}
    assert ocr_llm.compare_invoice_image(settings, data, ext, review=review)['reason'] == 'vision_authorized_uploads_required'
    generate.assert_not_called()
    assert ocr_llm.compare_invoice_image(settings, data, ext, review=review,
                                       scope_context=context)['status'] == 'completed'
    generate.assert_called_once()
    audit_path, = Path(settings.gemini_policy_audit_dir).glob('*.json')
    audit = json.loads(audit_path.read_text(encoding='utf-8'))
    assert audit['policy_mode'] == 'authorized_upload_environment'
    assert 'sharing_terms_version' not in audit and 'document_approval_reference' not in audit


def test_system_pdf_checks_server_policy_before_dispatch(vision_scope):
    import fitz
    settings, _, generate, path, policy, context, _ = vision_scope
    settings.gemini_vision_system_policy_enabled = True
    context['sharing_scope'] = 'pdf_original'
    with fitz.open() as document:
        document.new_page()
        data = document.tobytes()
    review = {'fields': {}, 'items': []}

    def call():
        return ocr_llm.compare_invoice_image(settings, data, 'pdf', review=review, scope_context=context)

    assert call()['reason'] == 'pdf_transfer_disabled'
    settings.gemini_vision_allow_pdf_transfer = True
    settings.gemini_auto_policy_mode = 'manifest'
    assert call()['reason'] == 'document_requires_approved_scope'
    settings.gemini_auto_policy_mode = 'approved_scope'
    settings.gemini_vision_sharing_mode = 'user_attestation'
    assert call()['reason'] == 'vision_admin_policy_unavailable'
    path.write_text(json.dumps(policy), encoding='utf-8')
    assert call()['reason'] == 'vision_admin_scope_required'
    generate.assert_not_called()
    path.write_text(json.dumps({**policy, 'file_types': ['pdf']}), encoding='utf-8')
    generate.return_value = '{"cells":[],"reviewed_pages":[1]}'
    assert call()['status'] == 'completed'
    generate.assert_called_once()


def test_system_policy_takes_priority_over_legacy_image_attestation(vision_scope):
    settings, data, generate, path, policy, context, field = vision_scope
    settings.gemini_vision_system_policy_enabled = True
    settings.gemini_vision_sharing_mode = 'user_attestation'
    assert ocr_llm.compare_invoice_image(settings, data, 'png', targets=[field],
                                        scope_context=context)['reason'] == 'vision_admin_policy_unavailable'
    generate.assert_not_called()
    path.write_text(json.dumps(policy), encoding='utf-8')
    assert ocr_llm.compare_invoice_image(settings, data, 'png', targets=[field],
                                        scope_context=context)['status'] == 'completed'
    generate.assert_called_once()


def test_vision_scope_approves_and_audits_without_individual_hash_manifest(vision_scope):
    settings, data, generate, path, policy, context, field = vision_scope
    path.write_text(json.dumps(policy), encoding='utf-8')
    approval, denied = ocr_llm.vision_image_access(settings, data, 'png', scope_context=context)
    assert denied is None and approval.sha256 == sha256(data).hexdigest()
    assert not Path(settings.gemini_policy_audit_dir).exists()
    result = ocr_llm.compare_invoice_image(settings, data, 'png', targets=[field], scope_context=context)
    assert result['status'] == 'completed'
    generate.assert_called_once()
    [record] = Path(settings.gemini_policy_audit_dir).glob('*.json')
    audit = json.loads(record.read_text(encoding='utf-8'))
    assert (audit['channel'], audit['scope_id'], audit['sha256'], audit['user_id'],
            audit['invoice_id'], audit['document_type']) == ('vision', 'mock-scope', approval.sha256, 3, 42, 'bill')
    assert 'prompt' not in audit and 'filename' not in audit


@pytest.mark.parametrize('override', [
    {'image_transfer_approved': False}, {'sensitivity': 'not_assessed'}, {'vision_document_types': ['einvoice']},
    {'file_types': ['jpg']}, {'user_ids': [4]}, {'scope_basis': 'authorized_source_documents',
                                             'authorized_source_roots': []},
])
def test_vision_scope_rejects_unapproved_image_or_context(vision_scope, override):
    settings, data, generate, path, policy, context, field = vision_scope
    path.write_text(json.dumps({**policy, **override}), encoding='utf-8')
    result = ocr_llm.compare_invoice_image(settings, data, 'png', targets=[field], scope_context=context)
    assert result['reason'] == 'vision_admin_scope_required'
    generate.assert_not_called()


def test_existing_text_scope_cannot_authorize_vision(vision_scope):
    settings, data, generate, path, policy, context, field = vision_scope
    del policy['image_transfer_approved'], policy['vision_document_types']
    path.write_text(json.dumps(policy), encoding='utf-8')
    result = ocr_llm.compare_invoice_image(settings, data, 'png', targets=[field], scope_context=context)
    assert result['reason'] == 'vision_admin_scope_required'
    generate.assert_not_called()


def test_organization_scope_needs_no_per_employee_listing_or_hash(vision_scope):
    settings, data, generate, path, policy, context, field = vision_scope
    policy.update(vision_employee_access='all', user_ids=[])
    path.write_text(json.dumps(policy), encoding='utf-8')
    from app.ocr_free_tier import automatic_policy_status

    assert automatic_policy_status(settings, 31, {'status': 'configured'}) == (False, 'user_not_authorized')
    for user_id in (31, 87):
        approval, denied = ocr_llm.vision_image_access(settings, data, 'png',
                                                       scope_context={**context, 'user_id': user_id})
        assert denied is None and approval.user_id == user_id
    result = ocr_llm.compare_invoice_image(settings, data, 'png', targets=[field],
                                            scope_context={**context, 'user_id': 87})
    assert result['status'] == 'completed'
    [record] = Path(settings.gemini_policy_audit_dir).glob('*.json')
    decision = json.loads(record.read_text(encoding='utf-8'))
    assert decision['scope_membership'] == 'administrator_organization_scope'
    assert decision['user_id'] == 87 and decision['sha256'] == sha256(data).hexdigest()
    generate.assert_called_once()


def test_organization_scope_does_not_approve_document_outside_policy(vision_scope):
    settings, data, generate, path, policy, context, field = vision_scope
    policy.update(vision_employee_access='all', user_ids=[])
    path.write_text(json.dumps(policy), encoding='utf-8')
    result = ocr_llm.compare_invoice_image(settings, data, 'png', targets=[field],
                                            scope_context={**context, 'document_type': 'einvoice'})
    assert result['reason'] == 'vision_admin_scope_required'
    generate.assert_not_called()


def test_app_attestation_is_explicit_and_audited_without_manifest(vision_scope):
    settings, data, generate, _, _, context, field = vision_scope
    settings.gemini_vision_sharing_mode = 'user_attestation'
    context = {key: value for key, value in context.items() if key != 'storage_root'}
    assert ocr_llm.vision_image_access(settings, data, 'png', preview=True) == (None, None)
    assert ocr_llm.compare_invoice_image(settings, data, 'png', targets=[field],
                                         scope_context=context)['reason'] == 'vision_sharing_authority_required'
    generate.assert_not_called()
    assert ocr_llm.compare_invoice_image(settings, data, 'png', targets=[field],
                                         scope_context={**context, 'sharing_terms_version': 1})['status'] == 'completed'
    generate.assert_called_once()
    [record] = Path(settings.gemini_policy_audit_dir).glob('*.json')
    audit = json.loads(record.read_text(encoding='utf-8'))
    assert audit['scope_membership'] == 'user_document_attestation'
    assert audit['sharing_terms_version'] == 1
    assert audit['sha256'] == sha256(data).hexdigest()
    assert 'document_approval_reference' not in audit


def test_revoked_scope_is_rechecked_before_dispatch(vision_scope, monkeypatch):
    settings, data, generate, path, policy, context, field = vision_scope
    path.write_text(json.dumps(policy), encoding='utf-8')
    original_check = ocr_llm.vision_image_access

    def check_then_revoke(*args, **kwargs):
        result = original_check(*args, **kwargs)
        path.unlink()
        return result

    monkeypatch.setattr(ocr_llm, 'vision_image_access', check_then_revoke)
    result = ocr_llm.compare_invoice_image(settings, data, 'png', targets=[field], scope_context=context)
    assert result['reason'] == 'vision_admin_scope_required'
    generate.assert_not_called()


def test_source_scoped_vision_requires_matching_bytes_and_writable_audit(vision_scope, tmp_path):
    settings, data, generate, path, policy, context, field = vision_scope
    source_root = tmp_path / 'approved-source'
    source_root.mkdir()
    policy.update(scope_basis='authorized_source_documents', authorized_source_roots=[str(source_root)])
    path.write_text(json.dumps(policy), encoding='utf-8')
    (source_root / 'sample.png').write_bytes(b'unmatched')
    assert ocr_llm.vision_image_access(settings, data, 'png', scope_context=context)[0] is None
    (source_root / 'sample.png').write_bytes(data)
    assert ocr_llm.vision_image_access(settings, data, 'png', scope_context=context)[0] is not None
    Path(settings.gemini_policy_audit_dir).write_text('not a directory', encoding='utf-8')
    result = ocr_llm.compare_invoice_image(settings, data, 'png', targets=[field], scope_context=context)
    assert result['reason'] == 'decision_store_unavailable'
    generate.assert_not_called()


@pytest.mark.parametrize('review,model', [
    (False, 'gemini-3.1-flash-lite'), (True, 'gemini-3.1-flash-lite'), (True, 'gemini-3.8-flash'),
    (True, 'gemini-2.5-flash-lite'),
    (True, 'gemini-3.5-flash-lite'),
])
def test_vision_serializes_documented_schema_over_real_sdk(monkeypatch, review, model):
    from google import genai
    from PIL import ImageDraw

    with Image.new('RGB', (400, 120), 'white') as image:
        if review:
            draw = ImageDraw.Draw(image)
            for x in range(0, 400, 80):
                draw.line((x, 0, x, 119), fill='black')
            for y in (0, 30, 60, 90, 119):
                draw.line((0, y, 399, y), fill='black')
            for index, name in enumerate(('Product', 'Tea', 'Cake', 'Milk')):
                for column, value in enumerate((name, 'Box', '2', '100', '200')):
                    draw.text((column * 80 + 4, index * 30 + 5), value, fill='black')
        buffer = BytesIO()
        image.save(buffer, format='PNG')
    png = buffer.getvalue()
    field = 'items[1].description'
    proposal = {'cells': [{'field': field, 'value': {'value': 'Bánh', 'evidence': 'Bánh'}}]}
    if review:
        proposal['cells'][0].update(field='new_items[2].description', state='observed',
                                    value={'value': 'Cake', 'evidence': 'Cake'},
                                    row_evidence='Cake | Box | 2 | 100 | 200')
    seen = []
    use_legacy_schema = False

    def deny_network(*_args, **_kwargs):
        pytest.fail('The SDK attempted to open a real network connection')

    monkeypatch.setattr(socket.socket, 'connect', deny_network)
    monkeypatch.setattr(socket.socket, 'connect_ex', deny_network)
    monkeypatch.setattr(socket, 'getaddrinfo', deny_network)

    def assert_subset(schema):
        assert set(schema) <= {'type', 'properties', 'required', 'additionalProperties',
                               'minItems', 'maxItems', 'items', 'enum'}
        for child in schema.get('properties', {}).values():
            assert_subset(child)
        if 'items' in schema:
            assert_subset(schema['items'])

    def respond(request):
        seen.append(request.method)
        assert request.url.host == 'generativelanguage.googleapis.com'
        assert request.url.path == f'/v1beta/models/{model}:streamGenerateContent'
        payload = json.loads(request.content)
        config = payload['generationConfig']
        assert set(config) == {'maxOutputTokens', 'responseMimeType', 'responseJsonSchema'}
        assert config['responseMimeType'] == 'application/json' and config['maxOutputTokens'] == (8192 if review else 2048)
        schema = config['responseJsonSchema']
        if review and 'maxItems' in schema['properties']['cells']:
            return httpx.Response(400, json={'error': {
                'code': 400, 'status': 'INVALID_ARGUMENT', 'message': 'Synthetic schema compilation limit',
            }})
        assert_subset(schema)
        if review:
            assert not {'minItems', 'maxItems'} & schema['properties']['cells'].keys()
        cell = schema['properties']['cells']['items']
        assert cell['required'] == (['field', 'value', 'state'] if review else ['field', 'value'])
        assert cell['properties']['value']['type'] == ['object', 'null']
        assert cell['properties']['value']['properties']['evidence']['type'] == ['string', 'null']
        if review:
            assert cell['properties']['state'] == {'type': 'string'}
            assert cell['properties']['row_evidence'] == {'type': ['string', 'null']}
        prompt, part = payload['contents'][0]['parts']
        assert ('local OCR snapshot' if review else field) in prompt['text']
        inline = part['inlineData']
        assert inline.get('mimeType', inline.get('mime_type')) == 'image/png'
        assert urlsafe_b64decode(inline['data']) == png
        event = {'candidates': [{'index': 0, 'finishReason': 'STOP', 'content': {
            'role': 'model', 'parts': [{'text': json.dumps(proposal)}],
        }}]}
        return httpx.Response(200, headers={'Content-Type': 'text/event-stream',
                                            'X-Goog-Request-Id': 'synthetic-request-601'},
                              text=f'data: {json.dumps(event)}\n\n')

    real_client = genai.Client

    def offline_client(**kwargs):
        options = kwargs['http_options']
        assert options.timeout == 20000 and options.retry_options.attempts == 1
        def transport(request):
            if use_legacy_schema:
                payload = json.loads(request.content)
                schema = payload['generationConfig']['responseJsonSchema']
                schema['properties']['cells'].update(minItems=0, maxItems=80)
                schema['properties']['cells']['items']['properties']['state']['enum'] = [
                    'observed', 'not_observed', 'not_applicable', 'unreadable',
                ]
                request = httpx.Request(request.method, request.url, json=payload)
            return respond(request)
        client_args = options.client_args or {}
        options.httpx_client = httpx.Client(
            transport=httpx.MockTransport(transport), trust_env=False,
            event_hooks=client_args.get('event_hooks'),
        )
        return real_client(**kwargs)

    monkeypatch.setattr(genai, 'Client', offline_client)
    settings = SimpleNamespace(gemini_api_key=SecretStr('offline-key'), gemini_max_output_tokens=8192)
    options = {'review': {'items': [], 'fields': {}}} if review else {'targets': [field]}
    if model != 'gemini-3.1-flash-lite':
        options['model'] = model
    if review and model == 'gemini-3.1-flash-lite':
        from google.genai.errors import ClientError
        use_legacy_schema = True
        with pytest.raises(ClientError) as error:
            ocr_llm._request_vision(settings, png, 'image/png', **options)
        assert ocr_llm._safe_http_error(error.value)['api_status'] == 'INVALID_ARGUMENT'
        assert seen == ['POST']
        seen.clear()
        use_legacy_schema = False
    trace = {'operation': 'vision', 'timestamp': '2026-12-04T10:00:00.000+00:00',
             '_diagnostic_started_monotonic': ocr_llm.monotonic(), 'transport_stage': 'before_dispatch'}
    trace_token = ocr_llm._gemini_transport_trace.set(trace)
    try:
        response = ocr_llm._request_vision(settings, png, 'image/png', **options)
    finally:
        ocr_llm._gemini_transport_trace.reset(trace_token)
    schema = ocr_llm.VisionReviewProposal if review else ocr_llm.VisionCellsProposal
    assert schema.model_validate_json(response, strict=True).model_dump() == proposal
    assert seen == ['POST']
    assert trace['client_init_ms'] >= 0
    assert trace['request_to_headers_ms'] >= 0
    assert trace['first_chunk_wait_ms'] >= 0
    assert trace['response_stream_ms'] >= 0
    assert trace['response_completed'] is True
    assert trace['request_id'] == 'synthetic-request-601'


def test_vision_timeout_log_contains_only_safe_timing_and_provider_diagnostics(comparison, monkeypatch, caplog):
    settings, data, _, _, _ = comparison
    image_hash = sha256(data).hexdigest()
    marker = 'PRIVATE_SYNTHETIC_PROMPT_MARKER'

    def timeout(*_args, **_kwargs):
        trace = ocr_llm._gemini_transport_trace.get()
        trace.update(client_init_ms=3, first_chunk_wait_ms=20000, total_ms=20000,
                     dispatch_attempted=True, transport_stage='response_stream')
        raise httpx.ReadTimeout(marker)

    monkeypatch.setattr(ocr_llm, '_request_vision', timeout)
    with caplog.at_level('WARNING', logger='app.gemini_vision'):
        result = ocr_llm.compare_invoice_image(settings, data, 'png')

    assert result['status'] == 'failed' and result['reason'] == 'timeout'
    assert 'model=gemini-3.1-flash-lite' in caplog.text
    assert 'client_init_ms=3' in caplog.text and 'first_chunk_wait_ms=20000' in caplog.text
    assert 'transport_stage=response_stream' in caplog.text and 'exception_type=ReadTimeout' in caplog.text
    assert 'http_status=-' in caplog.text and 'api_status=-' in caplog.text
    assert marker not in caplog.text and image_hash not in caplog.text
    assert 'mock-key' not in caplog.text and 'PRIVATE_SYNTHETIC' not in caplog.text


def test_review_pydantic_keeps_state_enum_and_array_limit():
    cell = {'field': 'invoice_date', 'state': 'unreadable', 'value': None}
    with pytest.raises(ValueError):
        ocr_llm.VisionReviewProposal.model_validate({'cells': [cell] * 81}, strict=True)
    with pytest.raises(ValueError):
        ocr_llm.VisionReviewProposal.model_validate({'cells': [{**cell, 'state': 'unknown'}]}, strict=True)


@pytest.mark.parametrize('cells,reason', [
    ([{'field': 'items[2].unit', 'value': None}], 'out_of_scope'),
    ([{'field': 'items[1].unit', 'value': {'value': 'Thùng'}}], 'unsupported_proposal'),
    ([{'field': 'items[1].unit', 'value': {'value': 'Thùng', 'evidence': '10 Hộp'}}], 'unsupported_proposal'),
    ([{'field': 'items[1].unit', 'value': None}], 'no_readable_proposal'),
    ([{'field': 'items[1].unit', 'value': {'value': 'x' * 501, 'evidence': 'x' * 501}}], 'invalid_json'),
])
def test_targeted_vision_rejects_out_of_scope_or_unbacked_values(comparison, cells, reason):
    settings, data, _, _, generate = comparison
    generate.return_value = json.dumps({'cells': cells}, ensure_ascii=False)
    result = ocr_llm.compare_invoice_image(settings, data, 'png', targets=['items[1].unit'])
    assert result['reason'] == reason and 'proposal' not in result


@pytest.mark.parametrize('setting,value,status,reason', [
    ('gemini_vision_enabled', False, 'disabled', None),
    ('gemini_vision_allow_image_transfer', False, 'skipped', 'image_transfer_disabled'),
    ('gemini_vision_model', 'gemini-3.1-flash-lite-image', 'skipped', 'configuration_unapproved'),
    ('gemini_billing_disabled_confirmed', False, 'skipped', 'configuration_unapproved'),
])
def test_vision_does_not_dispatch_without_configuration(comparison, setting, value, status, reason):
    settings, data, _, _, generate = comparison
    setattr(settings, setting, value)
    settings.gemini_allow_external_transfer = True
    result = ocr_llm.compare_invoice_image(settings, data, 'png')

    assert result['status'] == status
    assert result.get('reason') == reason
    generate.assert_not_called()


def test_vision_and_text_manifests_cannot_grant_each_other_permission(comparison):
    settings, data, grant, manifest, generate = comparison
    with pytest.raises(ValueError):
        load_approved_documents(manifest)
    grant['external_transfer_approved'] = grant.pop('image_transfer_approved')
    manifest.write_text(json.dumps({'documents': [grant]}), encoding='utf-8')
    assert load_approved_documents(manifest)
    assert ocr_llm.compare_invoice_image(settings, data, 'png')['reason'] == 'image_policy_unavailable'
    generate.assert_not_called()


def test_vision_revoked_or_unmatched_hash_stays_local(comparison):
    settings, data, _, manifest, generate = comparison
    manifest.write_text('{"documents":[]}', encoding='utf-8')
    assert ocr_llm.compare_invoice_image(settings, data, 'png')['reason'] == 'image_not_approved'
    generate.assert_not_called()


@pytest.mark.parametrize('ext', ['pdf', 'xml'])
def test_vision_skips_documents_other_than_images(comparison, ext):
    settings, data, _, _, generate = comparison
    assert ocr_llm.compare_invoice_image(settings, data, ext)['reason'] == 'document_sharing_disabled'
    generate.assert_not_called()


def test_vision_enforces_input_limits_and_mime(comparison, monkeypatch):
    settings, data, _, _, generate = comparison
    assert ocr_llm.compare_invoice_image(settings, data, 'jpg')['reason'] == 'invalid_image'
    monkeypatch.setattr(ocr_llm, '_VISION_PIXEL_LIMIT', 100)
    assert ocr_llm.compare_invoice_image(settings, data, 'png')['reason'] == 'image_pixel_limit'
    monkeypatch.setattr(ocr_llm, '_VISION_IMAGE_LIMIT', len(data) - 1)
    assert ocr_llm.compare_invoice_image(settings, data, 'png')['reason'] == 'image_size_limit'
    generate.assert_not_called()


@pytest.mark.parametrize('raw', ['{invalid', '{}', '{"items":null,"items":[]}', 'NaN'])
def test_vision_invalid_json_yields_only_fallback_metadata(comparison, raw):
    settings, data, _, _, generate = comparison
    generate.return_value = raw
    assert ocr_llm.compare_invoice_image(settings, data, 'png') == {
        'status': 'failed', 'reason': 'invalid_json',
    }
    generate.assert_called_once()


def test_vision_rejects_numeric_values_that_are_not_printed_strings(comparison):
    settings, data, _, _, generate = comparison
    payload = dict.fromkeys(ocr_llm.VisionInvoice.model_fields)
    payload['total_amount'] = {'value': 120000}
    generate.return_value = json.dumps(payload)
    assert ocr_llm.compare_invoice_image(settings, data, 'png')['reason'] == 'invalid_json'


def test_vision_timeout_returns_no_proposal_or_retry(comparison):
    settings, data, _, _, generate = comparison
    generate.side_effect = TimeoutError('private transport details')
    assert ocr_llm.compare_invoice_image(settings, data, 'png') == {
        'status': 'failed', 'reason': 'timeout', 'error_type': 'TimeoutError',
        'transport_stage': 'request_build',
    }
    generate.assert_called_once()


@pytest.mark.parametrize('code,expected', [(400, 'provider_invalid_request'), (403, 'provider_access_denied')])
def test_vision_distinguishes_provider_http_failures(comparison, code, expected):
    settings, data, _, _, generate = comparison
    error = RuntimeError('private provider message')
    error.response = SimpleNamespace(status_code=code)
    generate.side_effect = error
    result = ocr_llm.compare_invoice_image(settings, data, 'png', targets=['items[1].description'])
    assert result['reason'] == expected and result['http_status'] == code
    assert 'proposal' not in result
    generate.assert_called_once()


def test_vision_distinguishes_provider_network_failure(comparison):
    settings, data, _, _, generate = comparison
    generate.side_effect = httpx.ConnectError('private transport message')
    result = ocr_llm.compare_invoice_image(settings, data, 'png', targets=['items[1].description'])
    assert result['reason'] == 'provider_network_error'
    assert 'proposal' not in result
    generate.assert_called_once()


def test_vision_429_uses_cooldown_and_does_not_retry(comparison):
    settings, data, _, _, generate = comparison
    error = RuntimeError('private response details')
    error.code = 429
    generate.side_effect = error

    first = ocr_llm.compare_invoice_image(settings, data, 'png')
    assert first['reason'] == 'rate_limit'
    assert first['http_status'] == 429
    assert 'proposal' not in first
    assert ocr_llm.compare_invoice_image(settings, data, 'png') == {
        'status': 'deferred', 'reason': 'rate_limit',
    }
    generate.assert_called_once()


def test_vision_defers_at_local_request_ceiling(comparison):
    settings, data, _, _, generate = comparison
    settings.gemini_requests_per_minute = 1
    assert ocr_llm.compare_invoice_image(settings, data, 'png')['status'] == 'completed'
    assert ocr_llm.compare_invoice_image(settings, data, 'png') == {
        'status': 'deferred', 'reason': 'rate_limit',
    }
    generate.assert_called_once()
