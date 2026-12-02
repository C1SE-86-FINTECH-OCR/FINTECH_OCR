"""Unit tests for Vision using synthetic bytes and a mocked Gemini transport."""
from base64 import urlsafe_b64decode
from hashlib import sha256
from io import BytesIO
import json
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
    assert kwargs['timeout_seconds'] == 10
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


def test_targeted_vision_serializes_documented_schema_over_real_sdk(monkeypatch):
    from google import genai

    with Image.new('RGB', (12, 12), 'white') as image:
        buffer = BytesIO()
        image.save(buffer, format='PNG')
    png = buffer.getvalue()
    field = 'items[1].description'
    proposal = {'cells': [{'field': field, 'value': {'value': 'Bánh', 'evidence': 'Bánh'}}]}
    seen = []

    def deny_network(*_args, **_kwargs):
        pytest.fail('The SDK attempted to open a real network connection')

    monkeypatch.setattr(socket.socket, 'connect', deny_network)
    monkeypatch.setattr(socket.socket, 'connect_ex', deny_network)
    monkeypatch.setattr(socket, 'getaddrinfo', deny_network)

    def assert_subset(schema):
        assert set(schema) <= {'type', 'properties', 'required', 'additionalProperties',
                               'minItems', 'maxItems', 'items'}
        for child in schema.get('properties', {}).values():
            assert_subset(child)
        if 'items' in schema:
            assert_subset(schema['items'])

    def respond(request):
        seen.append(request.method)
        assert request.url.host == 'generativelanguage.googleapis.com'
        assert request.url.path == '/v1beta/models/gemini-3.1-flash-lite:streamGenerateContent'
        payload = json.loads(request.content)
        config = payload['generationConfig']
        assert set(config) == {'maxOutputTokens', 'responseMimeType', 'responseJsonSchema'}
        assert config['responseMimeType'] == 'application/json' and config['maxOutputTokens'] == 2048
        schema = config['responseJsonSchema']
        assert_subset(schema)
        cell = schema['properties']['cells']['items']
        assert cell['required'] == ['field', 'value']
        assert cell['properties']['value']['type'] == ['object', 'null']
        assert cell['properties']['value']['properties']['evidence']['type'] == ['string', 'null']
        prompt, part = payload['contents'][0]['parts']
        assert field in prompt['text']
        inline = part['inlineData']
        assert inline.get('mimeType', inline.get('mime_type')) == 'image/png'
        assert urlsafe_b64decode(inline['data']) == png
        event = {'candidates': [{'index': 0, 'finishReason': 'STOP', 'content': {
            'role': 'model', 'parts': [{'text': json.dumps(proposal)}],
        }}]}
        return httpx.Response(200, headers={'Content-Type': 'text/event-stream'},
                              text=f'data: {json.dumps(event)}\n\n')

    real_client = genai.Client

    def offline_client(**kwargs):
        options = kwargs['http_options']
        assert options.timeout == 10000 and options.retry_options.attempts == 1
        options.httpx_client = httpx.Client(transport=httpx.MockTransport(respond), trust_env=False)
        return real_client(**kwargs)

    monkeypatch.setattr(genai, 'Client', offline_client)
    settings = SimpleNamespace(gemini_api_key=SecretStr('offline-key'), gemini_max_output_tokens=8192)
    response = ocr_llm._request_vision(settings, png, 'image/png', targets=[field])
    assert ocr_llm.VisionCellsProposal.model_validate_json(response, strict=True).model_dump() == proposal
    assert seen == ['POST']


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
    assert ocr_llm.compare_invoice_image(settings, data, ext)['reason'] == 'unsupported_format'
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
