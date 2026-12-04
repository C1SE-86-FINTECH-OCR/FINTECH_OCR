"""On-demand, proposal-only Vision requests with a shared PostgreSQL ledger."""
from datetime import date, datetime, timedelta, timezone
from collections import Counter
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import logging
import re
from typing import Literal
from unicodedata import normalize
from threading import BoundedSemaphore
from time import monotonic, sleep

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text

from .models import ExtractionRun, InvoiceItem
from .invoice_lookup import LOOKUP_AI_FIELDS, lookup_ai_value
from .ocr_assistance import DOCUMENT_FIELDS, ITEM_FIELD, assess_vision_assistance, valid_vision_field
from .ocr_free_tier import (
    VISION_DOCUMENT_SCOPES, VISION_SHARING_TERMS_VERSION, vision_authorized_uploads, vision_uses_attestation,
)
from .ocr_llm import (
    VISION_CELL_PROMPT_VERSION, _VISION_IMAGE_LIMIT, _VISION_MODELS, compare_invoice_image, vision_image_access,
)


class InvoiceVisionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    extraction_run_id: int = Field(gt=0, strict=True)
    fields: list[str] = Field(default_factory=list, max_length=20)
    mode: Literal['targeted', 'review'] = 'targeted'
    retry_request_key: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    sharing_scope: Literal['pdf_original', 'xml_issue_summary'] | None = None
    revision: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    image_transfer_confirmed: bool = Field(
        default=False, strict=True,
        description='The user actively requested the transfer after disclosure; administrator approval is checked separately.',
    )
    sharing_terms_version: int | None = Field(default=None, strict=True)


class InvoiceVisionSelection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_key: str = Field(pattern=r'^[0-9a-f]{64}$')
    revision: str = Field(pattern=r'^[0-9a-f]{64}$')
    fields: list[str] = Field(min_length=1, max_length=20)


_PROJECT_LOCK = 820261129
_vision_logger = logging.getLogger('app.gemini_vision')
_VISION_WAITERS = BoundedSemaphore(4)
_VISION_USAGE_ROWS = """
    SELECT attempt FROM extraction_runs
    CROSS JOIN LATERAL jsonb_each(coalesce(cast(extracted_json AS jsonb)
        #> '{_ocr,vision_requests,attempts}', '{}'::jsonb)) AS attempts(key, attempt)
    UNION ALL
    SELECT jsonb_build_object('reserved_at', created_at, 'model', substr(action, 16))
    FROM audit_logs WHERE entity_type = 'vision_quota' AND action LIKE 'vision.reserve.%'
    UNION ALL
    SELECT jsonb_build_object('cooldown_until', created_at)
    FROM audit_logs WHERE entity_type = 'vision_quota' AND action = 'vision.cooldown'
"""
_PROJECT_USAGE = text(f"""
    WITH usage AS ({_VISION_USAGE_ROWS})
    SELECT count(*) FILTER (WHERE (attempt->>'reserved_at')::timestamptz > :minute),
           count(*) FILTER (WHERE (attempt->>'reserved_at')::timestamptz > :day),
           coalesce(bool_or((attempt->>'cooldown_until')::timestamptz > :now), false),
           coalesce(bool_or(attempt->>'status' = 'in_progress'
                            AND (attempt->>'reserved_at')::timestamptz > :active), false)
    FROM usage
""")
_MODEL_USAGE = text(f"""
    WITH usage AS ({_VISION_USAGE_ROWS})
    SELECT count(*) FILTER (WHERE (attempt->>'reserved_at')::timestamptz > :minute),
           count(*) FILTER (WHERE (attempt->>'reserved_at')::timestamptz > :day)
    FROM usage
    WHERE attempt->>'model' = :model
""")


_NUMERIC_FIELDS = {'quantity', 'unit_price', 'amount', 'total_amount'}
_REVIEW_HEADERS = {*DOCUMENT_FIELDS, 'subtotal', 'vat_rate', 'vat_amount', 'discount_amount'}
_PARTY_FIELDS = {'buyer_name', 'seller_tax_code', 'buyer_tax_code', 'invoice_symbol', 'seller_address', 'buyer_address'}
_SUPPLEMENTAL = {'discount_amount', 'seller_address', 'buyer_address'}
_REVIEW_HEADERS.update(_PARTY_FIELDS)
_REVIEW_NUMBERS = _NUMERIC_FIELDS | {'subtotal', 'vat_rate', 'vat_amount', 'discount_amount'}
_ROW_FIELDS = ('description', 'unit', 'quantity', 'unit_price', 'amount')
_NEW_CELL = re.compile(r'new_items\[([1-9][0-9]{0,2})\]\.(' + '|'.join(_ROW_FIELDS) + ')')
_NEW_ROW = re.compile(r'new_items\[([1-9][0-9]{0,2})\]')
_REVIEW_KEY = '@review-v1'
_UPLOAD_REVIEW_KEY = '@upload-review-v1'
_REVIEW_VALIDATOR_VERSION = 2


def _fields(request):
    fields = sorted(request.fields)
    if not fields or len(set(fields)) != len(fields) or any(
            not valid_vision_field(field) for field in fields):
        raise HTTPException(422, 'invalid_vision_fields')
    return fields


def _key(digest, run_id, model, fields, revision=None):
    identity = [digest, run_id, model, VISION_CELL_PROMPT_VERSION, fields]
    if revision is not None:
        identity.append(revision)
    return sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()


def _attempts(run):
    return ((run.extracted_json or {}).get('_ocr') or {}).get('vision_requests', {}).get('attempts', {})


def _save_attempt(run, key, attempt):
    original = run.extracted_json or {}
    metadata = original.get('_ocr') or {}
    run.extracted_json = {**original, '_ocr': {
        **metadata, 'vision_requests': {'version': 1, 'attempts': {**_attempts(run), key: attempt}},
    }}


def _item_signature(item):
    def number(key):
        value = item.get(key)
        if value is None:
            return None
        return Decimal(str(value))

    return (item.get('line_no'), item.get('description'), item.get('unit'),
            number('quantity'), number('unit_price'), number('amount'))


def _saved_targets(saved, current_lines):
    if not isinstance(saved, dict) or saved.get('version') != 1 or saved.get('status') != 'candidates_available':
        raise HTTPException(409, 'no_vision_targets')
    targets = saved.get('targets')
    if not isinstance(targets, list) or not targets:
        raise HTTPException(409, 'vision_targets_changed')
    seen = set()
    for target in targets:
        if not isinstance(target, dict):
            raise HTTPException(409, 'vision_targets_changed')
        field, line = target.get('field'), target.get('line_no')
        match = ITEM_FIELD.fullmatch(field) if isinstance(field, str) else None
        valid_line = ('line_no' in target and line is None) if field in DOCUMENT_FIELDS else (
            match and type(line) is int and line == int(match[1]) and line in current_lines)
        if (not valid_line or field in seen
                or target.get('evidence_state') not in ('conflict', 'unreadable')):
            raise HTTPException(409, 'vision_targets_changed')
        seen.add(field)
    return targets


def _validate_targets(original, current_items, fields):
    local_items = original.get('items') or []
    metadata = original.get('_ocr') or {}
    try:
        same_items = sorted(map(_item_signature, local_items), key=lambda row: row[0]) == [
            _item_signature(item) for item in current_items
        ]
    except (ValueError, TypeError, InvalidOperation):
        same_items = False
    if not same_items:
        raise HTTPException(409, 'stale_invoice_items')
    saved = _saved_targets(metadata.get('vision_assistance'), {item['line_no'] for item in current_items})
    fresh = assess_vision_assistance(original, local_items, metadata)
    allowed = {target['field'] for target in saved} & {target['field'] for target in fresh['targets']}
    if not set(fields) <= allowed:
        raise HTTPException(409, 'vision_targets_changed')


def _same_value(key, left, right):
    if left is None or right is None:
        return left is right
    if key in _REVIEW_NUMBERS:
        try:
            return Decimal(str(left)) == Decimal(str(right))
        except InvalidOperation:
            return False
    return str(left) == str(right)


def _validate_document_snapshot(original, invoice, fields):
    for key in DOCUMENT_FIELDS:
        if key in fields and not _same_value(key, original.get(key), getattr(invoice, key)):
            raise HTTPException(409, 'vision_targets_changed')


def _normalize_proposal_value(key, literal):
    literal = literal.strip()
    if key == 'invoice_date':
        try:
            if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', literal):
                return date.fromisoformat(literal).isoformat()
            match = re.fullmatch(r'([0-9]{1,2})([/.-])([0-9]{1,2})\2([0-9]{4})', literal)
            if match:
                return date(int(match[4]), int(match[3]), int(match[1])).isoformat()
        except ValueError:
            pass
        return None
    if key == 'invoice_number':
        return literal if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9./_-]{0,49}', literal) else None
    if key in ('seller_tax_code', 'buyer_tax_code'):
        return literal if re.fullmatch(r'[0-9]{10}(?:-?[0-9]{3})?', literal) else None
    if key == 'invoice_symbol':
        return literal if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9./_-]{0,39}', literal) else None
    if key == 'vat_rate':
        literal = literal.removesuffix('%').strip()
        if re.fullmatch(r'[0-9]{1,3}(?:[.,][0-9]{1,2})?', literal):
            rate = Decimal(literal.replace(',', '.'))
            return str(rate) if rate <= 100 else None
        return None
    if key in _REVIEW_NUMBERS:
        if key == 'quantity':
            # A lone separator and three digits can be a group or a fraction.
            if not re.fullmatch(r'[0-9]{1,15}(?:[.,][0-9]{1,2})?', literal):
                return None
            return literal.replace(',', '.')
        if re.fullmatch(r'[0-9]{1,3}([., ])[0-9]{3}(?:\1[0-9]{3}){0,4}', literal):
            literal = re.sub(r'[., ]', '', literal)
        if re.fullmatch(r'[0-9]{1,16}(?:[.,][0-9]{1,2})?', literal):
            return literal.replace(',', '.')
        return None
    limit = {'description': 500, 'unit': 30, 'seller_address': 500, 'buyer_address': 500}.get(key, 255)
    return literal if 0 < len(literal) <= limit and any(char.isalnum() for char in literal) else None


def _line_amount_conflicts(values):
    keys = ('quantity', 'unit_price', 'amount')
    if any(values.get(key) is None for key in keys):
        return False
    quantity, price, amount = (Decimal(str(values[key])) for key in keys)
    return abs(quantity * price - amount) > Decimal('0.01')


def _validate_proposal(outcome, items):
    if outcome.get('status') != 'completed':
        return outcome
    rows = {item['line_no']: dict(item) for item in items}
    numeric_cells = {}
    cells = []
    for entry in outcome['proposal']['cells']:
        field = entry['field']
        match = ITEM_FIELD.fullmatch(field)
        key = match[2] if match else field
        value = entry['value']
        normalized = _normalize_proposal_value(key, value['value']) if value else None
        if normalized is None:
            cells.append({'field': field, 'value': None})
            continue
        cell = dict(entry)
        if key in _NUMERIC_FIELDS or key == 'invoice_date':
            cell['normalized_value'] = normalized
        cells.append(cell)
        if match and key in _NUMERIC_FIELDS:
            line = int(match[1])
            rows[line][key] = normalized
            numeric_cells.setdefault(line, []).append(cell)
    for line, proposed in numeric_cells.items():
        if _line_amount_conflicts(rows[line]):
            for cell in proposed:
                cell['value'] = None
                cell.pop('normalized_value')
    if not any(cell['value'] for cell in cells):
        return {'status': 'skipped', 'reason': 'no_readable_proposal'}
    return {**outcome, 'proposal': {**outcome['proposal'], 'cells': cells}}


def _source_hints(original, fields):
    metadata = original.get('_ocr') or {}
    evidence = assess_vision_assistance(original, original.get('items') or [], metadata)
    sizes = {page['page']: page['raster_size'] for page in metadata.get('evidence', {}).get('pages', [])
             if 'page' in page and 'raster_size' in page}
    hints = {}
    for target in evidence['targets']:
        if target['field'] not in fields:
            continue
        region = target['region']
        width, height = sizes[region['page']]
        hints[target['field']] = [[round(x0 / width, 3), round(y0 / height, 3),
                                   round(x1 / width, 3), round(y1 / height, 3)]
                                  for x0, y0, x1, y1 in region['boxes']]
    return hints


def _printed_text(value):
    return ''.join(char for char in normalize('NFKD', str(value or '')).casefold() if char.isalnum())


def _review_snapshot(original):
    fields = {key: original.get(key) for key in sorted(_REVIEW_HEADERS)}
    metadata = original.get('_ocr') or {}
    retail = (metadata.get('retail') or {}).get('fields') or {}
    for key in ('seller_address', 'buyer_address'):
        fields[key] = (metadata.get('document_addresses', {}).get(key, {}).get('value')
                       or retail.get(key, {}).get('value'))
    fields['discount_amount'] = retail.get('discount_amount', {}).get('value')
    if not retail:
        observed = {str(row['value']) for row in metadata.get('financial_context', {}).get('observations', [])
                    if row.get('role') == 'discount' and row.get('scope') == 'document' and row.get('value') is not None}
        if len(observed) == 1:
            fields['discount_amount'] = next(iter(observed))
    return {'fields': fields,
            'items': [{key: row.get(key) for key in ('line_no', *_ROW_FIELDS)}
                      for row in (original.get('items') or [])]}


def _duplicate_row(row, existing):
    name = _printed_text(row['description'])
    for other in existing:
        if name == _printed_text(other.get('description')):
            return True
        comparable = [key for key in ('quantity', 'unit_price', 'amount')
                      if row.get(key) is not None and other.get(key) is not None]
        if len(comparable) >= 2 and all(_same_value(key, row[key], other[key]) for key in comparable):
            return True
    return False


def _review_warnings(headers, rows):
    warnings = ['line_arithmetic_conflict' for row in rows if _line_amount_conflicts(row)]
    values = {key: Decimal(str(headers[key])) for key in ('subtotal', 'vat_amount', 'vat_rate', 'discount_amount', 'total_amount')
              if headers.get(key) is not None}
    subtotal, vat, rate, discount, total = (values.get(key) for key in
                                           ('subtotal', 'vat_amount', 'vat_rate', 'discount_amount', 'total_amount'))
    if subtotal is not None and vat is not None and rate is not None and discount == 0:
        if abs(subtotal * rate / 100 - vat) > Decimal('1'):
            warnings.append('vat_arithmetic_conflict')
    if None not in (subtotal, vat, discount, total):
        if abs(subtotal + vat - discount - total) > Decimal('1'):
            warnings.append('total_arithmetic_conflict')
    return list(dict.fromkeys(warnings))


def _validate_review(outcome, snapshot, *, compare_existing=False):
    if outcome.get('status') != 'completed':
        return outcome
    originals = snapshot['items']
    rows = {row['line_no']: dict(row) for row in originals}
    headers = dict(snapshot['fields'])
    cells, additions, unresolved, lookup_candidates = [], {}, [], {}
    raw_cells = outcome['proposal']['cells']
    field_counts = Counter(entry['field'] for entry in raw_cells)
    rejected_fields = Counter()
    diagnostics = {}
    reported = set()
    new_positions = set()
    row_quotes = {entry['field']: (entry.get('row_evidence') or '', entry.get('source_page')) for entry in raw_cells
                  if field_counts[entry['field']] == 1 and entry['field'].endswith('.description')
                  and entry['state'] == 'observed'}

    def count(key, reason):
        diagnostics.setdefault(key, Counter())[reason] += 1

    def contains(literal, evidence):
        literal = ' '.join(literal.split()).casefold()
        evidence = ' '.join(evidence.split()).casefold()
        return bool(literal and re.search(r'(?<!\w)(?<!\d[.,])' + re.escape(literal)
                                          + r'(?!\w)(?![.,]\d)', evidence))

    def linked(anchor, evidence, field, page):
        quote, quote_page = row_quotes.get(field.rsplit('.', 1)[0] + '.description', ('', None))
        fragment = _printed_text(evidence)
        return bool(anchor and fragment and (anchor in fragment
                    or page == quote_page and anchor in _printed_text(quote) and contains(evidence, quote)))

    for entry in raw_cells:
        field, state, value = entry['field'], entry['state'], entry['value']
        if field_counts[field] > 1:
            rejected_fields['duplicate'] += 1
            continue
        match, added = ITEM_FIELD.fullmatch(field), _NEW_CELL.fullmatch(field)
        line = int(match[1]) if match else None
        if field not in _REVIEW_HEADERS and field not in LOOKUP_AI_FIELDS and not added and line not in rows:
            rejected_fields['outside_snapshot'] += 1
            continue
        key = (match or added)[2] if match or added else field
        reported.add(field)
        if added:
            new_positions.add(int(added[1]))
        current = None if added else (rows[line] if match else headers).get(key)
        if not added and current not in (None, '') and not compare_existing:
            continue
        if state != 'observed' or not value:
            if value is not None:
                return {'status': 'failed', 'reason': 'unsupported_proposal'}
            if match or added:
                count(key, 'model_missing')
            if not added and field not in LOOKUP_AI_FIELDS and current in (None, ''):
                unresolved.append({'field': field, 'state': 'unreadable' if state == 'observed' else state})
            continue
        literal = value['value'].strip()
        evidence = ' '.join((value.get('evidence') or '').split())
        if field in LOOKUP_AI_FIELDS:
            if contains(literal, evidence) and (verified := lookup_ai_value(field, literal, evidence)):
                lookup_candidates[field] = {**verified, 'source': 'gemini', 'page': entry.get('source_page')}
            continue
        normalized = _normalize_proposal_value(key, literal)
        if normalized is None:
            if match or added:
                count(key, 'normalization_failed')
            continue
        if not evidence:
            if match or added:
                count(key, 'evidence_missing')
            continue
        if not contains(literal, evidence):
            if match or added:
                count(key, 'evidence_mismatch')
            continue
        if not added and _same_value(key, current, normalized):
            continue
        if match and key != 'description':
            source_row = next(row for row in originals if row['line_no'] == line)
            anchor = _printed_text(source_row.get('description'))
            if not linked(anchor, evidence, field, entry.get('source_page')) or sum(
                    _printed_text(row.get('description')) == anchor for row in originals) != 1:
                count(key, 'evidence_mismatch')
                continue
        cell = {'field': field, 'value': value, 'normalized_value': normalized}
        if entry.get('source_page') is not None:
            cell['source_page'] = entry['source_page']
        if added:
            additions.setdefault(int(added[1]), {})[key] = cell
        else:
            cells.append(cell)
            (rows[line] if match else headers)[key] = normalized
    new_rows = []
    for position in new_positions:
        for key in _ROW_FIELDS:
            if f'new_items[{position}].{key}' not in reported:
                count(key, 'model_missing')
    for row in originals:
        for key in _ROW_FIELDS:
            if row.get(key) in (None, '') and f"items[{row['line_no']}].{key}" not in reported:
                count(key, 'model_missing')
    for position, entries in sorted(additions.items()):
        desc = entries.get('description')
        if desc is None or position > len(rows) + len(additions):
            continue
        name = _printed_text(desc['normalized_value'])
        usable = {}
        for key, cell in entries.items():
            if cell.get('source_page') == desc.get('source_page') and linked(
                    name, cell['value']['evidence'], cell['field'], cell.get('source_page')):
                usable[key] = cell
            else:
                count(key, 'evidence_mismatch')
        values = {key: usable[key]['normalized_value'] if key in usable else None for key in _ROW_FIELDS}
        if not values['description'] or _duplicate_row(values, [*originals, *(row['values'] for row in new_rows)]):
            continue
        new_rows.append({'field': f'new_items[{position}]', 'position': position, 'values': values,
                         **({'source_page': desc['source_page']} if 'source_page' in desc else {}),
                         'evidence': {key: cell['value']['evidence'] for key, cell in usable.items()}})
    report = {**outcome, 'line_item_diagnostics': {key: dict(counts) for key, counts in diagnostics.items()},
              'proposal': {'cells': cells[:20], 'new_rows': new_rows[:20],
                                   'unresolved': unresolved,
                                   'warnings': _review_warnings(headers, [*rows.values(),
                                                                          *(row['values'] for row in new_rows)])}}
    if lookup_candidates:
        report['proposal']['lookup_candidates'] = lookup_candidates
    if not cells and not new_rows and not lookup_candidates:
        if rejected_fields:
            return {'status': 'failed', 'reason': 'out_of_scope', 'review_scope_diagnostics': dict(rejected_fields)}
        report['reason'] = 'no_readable_proposal'
    if rejected_fields:
        report['review_scope_diagnostics'] = dict(rejected_fields)
    if 'reviewed_pages' in outcome['proposal']:
        report['proposal']['reviewed_pages'] = outcome['proposal']['reviewed_pages']
    return report


def _read_source(file, storage_root, *, documents=False):
    ext = 'jpg' if file.file_type == 'jpeg' else file.file_type
    if ext not in ('jpg', 'png') and not (documents and ext in VISION_DOCUMENT_SCOPES):
        raise HTTPException(415, 'unsupported_vision_format')
    path = (storage_root / file.storage_key).resolve()
    suffixes = ('.jpg', '.jpeg') if ext == 'jpg' else ('.' + ext,)
    if not path.is_relative_to(storage_root) or path.suffix.lower() not in suffixes:
        raise HTTPException(409, 'invalid_vision_source')
    try:
        with path.open('rb') as image:
            data = image.read(_VISION_IMAGE_LIMIT + 1)
    except OSError:
        raise HTTPException(409, 'vision_source_unavailable') from None
    if len(data) > _VISION_IMAGE_LIMIT:
        raise HTTPException(413, 'image_size_limit')
    if not file.checksum_sha256 or sha256(data).hexdigest() != file.checksum_sha256:
        raise HTTPException(409, 'vision_source_hash_mismatch')
    return ext, data


def _load_request(db, invoice, request, fields, root, settings):
    run = db.scalar(select(ExtractionRun).where(ExtractionRun.invoice_id == invoice.id)
                    .order_by(ExtractionRun.id.desc()).limit(1).with_for_update()
                    .execution_options(populate_existing=True))
    if run is None or run.id != request.extraction_run_id or run.status != 'completed':
        raise HTTPException(409, 'stale_extraction_run')
    original = run.extracted_json or {}
    if original.get('document_type') != invoice.document_type:
        raise HTTPException(409, 'unsupported_vision_document')
    source_format = (original.get('_ocr') or {}).get('source_format')
    review = fields in ([_REVIEW_KEY], [_UPLOAD_REVIEW_KEY])
    if review and invoice.source_file.file_type in VISION_DOCUMENT_SCOPES:
        ext, data = _read_source(invoice.source_file, root, documents=True)
    else:
        ext, data = _read_source(invoice.source_file, root)
    if (source_format is not None or not review) and source_format not in (
            {'jpg', 'jpeg'} if ext == 'jpg' else {ext}):
        raise HTTPException(409, 'vision_source_format_changed')
    if ext == 'xml' and not (original.get('_ocr') or {}).get('xml_review', {}).get('issues'):
        raise HTTPException(409, 'xml_no_issues')
    if not review:
        _validate_targets(original, _row_values(vision_rows(db, invoice.id)), fields)
        _validate_document_snapshot(original, invoice, fields)
    _, denied = vision_image_access(settings, data, ext, **_scope_arguments(settings, invoice, root, request))
    if denied:
        raise HTTPException(403, denied.get('reason', 'vision_disabled'))
    return run, ext, data


def vision_system_policy_blocker(settings):
    if vision_authorized_uploads(settings):
        return None
    if vision_uses_attestation(settings):
        return 'system_sharing_mode_mismatch'
    if not getattr(settings, 'gemini_vision_system_policy_enabled', False):
        return 'system_sharing_disabled'
    return None


def vision_uses_system_policy(settings):
    return vision_system_policy_blocker(settings) is None


def _scope_arguments(settings, invoice, root, request=None):
    attestation = vision_uses_attestation(settings)
    if vision_authorized_uploads(settings):
        return {'scope_context': {
            'user_id': invoice.source_file.uploaded_by, 'invoice_id': invoice.id,
            'document_type': invoice.document_type,
            'sharing_scope': VISION_DOCUMENT_SCOPES.get(getattr(invoice.source_file, 'file_type', None)),
        }}
    if not attestation and getattr(settings, 'gemini_auto_policy_mode', 'manifest') != 'approved_scope':
        return {}
    context = {'user_id': invoice.source_file.uploaded_by, 'invoice_id': invoice.id,
               'document_type': invoice.document_type}
    if attestation:
        context['sharing_terms_version'] = request.sharing_terms_version if request else None
        if request and request.sharing_scope is not None:
            context['sharing_scope'] = request.sharing_scope
    else:
        context['storage_root'] = root
        if vision_uses_system_policy(settings):
            scope = VISION_DOCUMENT_SCOPES.get(getattr(invoice.source_file, 'file_type', None))
            if scope:
                context['sharing_scope'] = scope
    return {'scope_context': context}


def _reserve_project(db, settings, now):
    if not db.scalar(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': _PROJECT_LOCK}):
        return 'request_in_progress'
    minute, day, cooldown, active = db.execute(_PROJECT_USAGE, {
        'now': now, 'minute': now - timedelta(minutes=1), 'day': now - timedelta(days=1),
        'active': now - timedelta(minutes=1),
    }).one()
    if cooldown or minute >= settings.gemini_requests_per_minute or day >= settings.gemini_requests_per_day:
        return 'rate_limit'
    return 'request_in_progress' if active else None


def _response(attempt, *, reused=False):
    public = ('version', 'status', 'reason', 'extraction_run_id', 'model', 'fields', 'proposal',
              'request_key', 'revision', 'mode', 'origin', 'http_status', 'transport_stage',
              'stage', 'attempt_number', 'retry_count', 'fallback_status')
    return {**{key: attempt[key] for key in public if key in attempt}, 'reused': reused}


def _temporary_vision_failure(outcome):
    if (outcome.get('http_status') in (400, 401, 403, 429)
            or outcome.get('reason') in ('provider_invalid_request', 'rate_limit')
            or outcome.get('status') != 'failed'):
        return False
    return (outcome.get('http_status') == 503 or outcome.get('reason') == 'timeout'
            or (outcome.get('reason') in ('provider_error', 'provider_network_error')
                and outcome.get('http_status') is None
                and outcome.get('transport_stage') == 'response_stream'))


def _retryable_review_chain(attempts, latest):
    if latest.get('mode') != 'review' or latest.get('status') != 'failed':
        return False
    chain = [latest]
    parent_key = latest.get('retry_of')
    while parent_key and len(chain) <= 4:
        parent = attempts.get(parent_key)
        if parent is None:
            break
        chain.append(parent)
        parent_key = parent.get('retry_of')
    if any(entry.get('origin') == 'retry' for entry in chain):
        return False
    if latest.get('reason') == 'out_of_scope' and latest.get('http_status') is None:
        return (latest.get('origin') == 'upload' and latest.get('fields') == [_UPLOAD_REVIEW_KEY]
                and latest.get('review_validator_version') is None
                and 'review_scope_diagnostics' not in latest)
    if (latest.get('http_status') in (400, 401, 403, 429)
            or latest.get('reason') in ('provider_invalid_request', 'provider_access_denied', 'rate_limit')
            or not _temporary_vision_failure(latest)):
        return False
    return any(_temporary_vision_failure(entry) for entry in chain)


def _await_project_slot(db, prepare, settings, check_slot=None):
    deadline = monotonic() + getattr(settings, 'gemini_vision_queue_wait_seconds', 0)
    waiting = False
    try:
        while True:
            context, prior = prepare()
            if prior:
                return None, prior
            now = datetime.now(timezone.utc)
            blocked = _reserve_project(db, settings, now)
            if not blocked and check_slot:
                blocked = check_slot(context)
            if not blocked:
                return (*context, now), None
            db.rollback()  # Release invoice, extraction and advisory locks before waiting.
            remaining = deadline - monotonic()
            if blocked != 'request_in_progress':
                return None, {'version': 1, 'status': 'deferred', 'reason': blocked, 'reused': False}
            if remaining <= 0 or (not waiting and not _VISION_WAITERS.acquire(blocking=False)):
                return None, {'version': 1, 'status': 'deferred', 'reason': 'project_busy', 'reused': False}
            waiting = True
            sleep(min(remaining, 1))
    finally:
        if waiting:
            _VISION_WAITERS.release()


def request_invoice_vision(db, request, *, settings, storage_root, load_invoice, user_id, get_revision=None,
                           automatic=False, on_dispatch=None, on_validation=None, retry_of=None, fallback_of=None,
                           manual_retry_chain=False):
    review = request.mode == 'review'
    retry_parent = request.retry_request_key
    if retry_parent and (automatic or not review):
        raise HTTPException(422, 'invalid_vision_retry')
    if review and (request.fields or request.revision is None):
        raise HTTPException(422, 'invalid_vision_fields')
    fields = [(_UPLOAD_REVIEW_KEY if automatic else _REVIEW_KEY)] if review else _fields(request)
    key_fields = [*fields, '@retry-1'] if retry_of else fields
    if retry_parent:
        key_fields = [*fields, '@manual-retry', retry_parent]
    fallback_model = getattr(settings, 'gemini_vision_fallback_model', '')
    fallback_rpm = getattr(settings, 'gemini_vision_fallback_requests_per_minute', 0)
    fallback_rpd = getattr(settings, 'gemini_vision_fallback_requests_per_day', 0)
    fallback_enabled = (fallback_model in _VISION_MODELS and fallback_model != settings.gemini_vision_model
                        and fallback_rpm > 0 and fallback_rpd > 0)
    model = fallback_model if fallback_of and fallback_enabled else settings.gemini_vision_model
    log_model = model if model in _VISION_MODELS else 'unrecognized'
    attempt_number = 3 if fallback_of else 2 if retry_of else 1
    if fallback_of:
        if not fallback_enabled:
            raise HTTPException(403, 'vision_fallback_unavailable')
        key_fields = [*key_fields, '@model-fallback', fallback_of]
    invoice = load_invoice()
    if not settings.gemini_vision_enabled:
        raise HTTPException(403, 'vision_disabled')
    system_policy = vision_uses_system_policy(settings)
    if not system_policy and not request.image_transfer_confirmed:
        raise HTTPException(403, 'vision_image_consent_required')
    if vision_uses_attestation(settings) and request.sharing_terms_version != VISION_SHARING_TERMS_VERSION:
        raise HTTPException(403, 'vision_sharing_authority_required')
    if db.get_bind().dialect.name != 'postgresql':
        raise HTTPException(503, 'vision_shared_budget_unavailable')
    # Other Gemini paths do not write this ledger. Require this deployment to
    # reserve its Gemini project for on-demand Vision before allowing dispatch.
    if settings.gemini_enabled:
        raise HTTPException(503, 'vision_requires_exclusive_project_budget')

    def prepare():
        nonlocal invoice
        current_invoice, invoice = invoice if invoice is not None else load_invoice(), None
        run, _, _ = _load_request(db, current_invoice, request, fields, storage_root, settings)
        revision = get_revision(current_invoice, run) if get_revision else None
        if request.revision is not None and request.revision != revision:
            raise HTTPException(409, 'vision_revision_changed')
        digest = current_invoice.source_file.checksum_sha256
        key = _key(digest, run.id, model, key_fields, revision)
        attempts = _attempts(run)
        prior = attempts.get(key)
        if prior:
            # Replay the last recorded step of this chain without dispatching.
            for _ in range(4):
                child = next((entry for entry in attempts.values()
                              if entry.get('retry_of') == prior.get('request_key')
                              and entry.get('request_key') != prior.get('request_key')
                              and (entry.get('stage') in ('primary_retry', 'model_fallback')
                                   or entry.get('origin') == 'upload' and automatic)), None)
                if child is None:
                    break
                prior = child
            if (prior['status'] == 'in_progress'
                    and datetime.fromisoformat(prior['reserved_at']) < datetime.now(timezone.utc) - timedelta(minutes=1)):
                prior = {**prior, 'status': 'deferred', 'reason': 'dispatch_unconfirmed'}
            return None, _response(prior, reused=True)
        if retry_parent:
            attempts = _attempts(run)
            latest_key = max((entry for entry in attempts if attempts[entry].get('revision') == revision),
                             key=lambda entry: attempts[entry]['reserved_at'], default=None)
            if latest_key != retry_parent or not _retryable_review_chain(attempts, attempts[latest_key]):
                raise HTTPException(409, 'vision_retry_not_available')
        return (run, revision, key, digest), None

    def check_fallback_quota(_context):
        now = datetime.now(timezone.utc)
        minute, day = db.execute(_MODEL_USAGE, {
            'model': model, 'minute': now - timedelta(minutes=1), 'day': now - timedelta(days=1),
        }).one()
        if minute >= fallback_rpm or day >= fallback_rpd:
            return 'rate_limit'
        return None

    slot, deferred = _await_project_slot(db, prepare, settings, check_fallback_quota if fallback_of else None)
    if deferred:
        if not deferred['reused']:
            _vision_logger.info('vision_reservation model=%s attempt=%d retry_count=%d fallback=%s status=%s reason=%s',
                                log_model, attempt_number, attempt_number - 1,
                                'blocked' if fallback_of else 'available' if fallback_enabled else 'disabled',
                                deferred['status'], deferred['reason'])
        return deferred
    run, revision, key, digest, now = slot
    attempt = {'version': 1, 'status': 'in_progress', 'reserved_at': now.isoformat(),
               'extraction_run_id': request.extraction_run_id, 'model': model,
               'prompt_version': VISION_CELL_PROMPT_VERSION, 'fields': fields, 'requested_by': user_id,
               'source_sha256': digest, 'attempt_number': attempt_number,
               'retry_count': attempt_number - 1,
               'request_key': key, 'revision': revision}
    if review:
        attempt['review_validator_version'] = _REVIEW_VALIDATOR_VERSION
    if system_policy:
        attempt['sharing_authority'] = ('authorized_upload_environment' if vision_authorized_uploads(settings)
                                        else 'system_policy')
    elif request.image_transfer_confirmed:
        attempt['image_transfer_confirmed'] = True
    if vision_uses_attestation(settings):
        attempt['sharing_terms_version'] = request.sharing_terms_version
        if request.sharing_scope:
            attempt['sharing_scope'] = request.sharing_scope
    if review:
        attempt['mode'] = 'review'
    if automatic:
        attempt['origin'] = 'upload'
    if retry_of:
        attempt.update(retry_of=retry_of, stage='primary_retry')
    if retry_parent:
        attempt.update(origin='retry', retry_of=retry_parent)
    elif manual_retry_chain:
        attempt['origin'] = 'retry'
    if fallback_of:
        attempt.update(stage='model_fallback', retry_of=fallback_of)
    _save_attempt(run, key, attempt)
    db.commit()  # A durable reservation prevents redispatch after worker failure.

    try:
        invoice = load_invoice()
        run, ext, data = _load_request(db, invoice, request, fields, storage_root, settings)
        current_revision = get_revision(invoice, run) if get_revision else None
        if _key(invoice.source_file.checksum_sha256, run.id, model, key_fields, current_revision) != key:
            raise HTTPException(409, 'vision_source_changed')
    except HTTPException:
        # The reservation remains charged, but no approved image was dispatched.
        run = db.scalar(select(ExtractionRun).where(ExtractionRun.id == request.extraction_run_id)
                        .with_for_update().execution_options(populate_existing=True))
        if run is not None:
            _save_attempt(run, key, {**attempt, 'status': 'skipped', 'reason': 'request_no_longer_valid'})
            db.commit()
        raise

    original = run.extracted_json or {}
    scope = _scope_arguments(settings, invoice, storage_root, request)
    if fallback_of:
        scope['model'] = model
    if on_dispatch:
        on_dispatch(attempt)
    if review:
        snapshot = ({'xml_issues': (original.get('_ocr') or {}).get('xml_review', {}).get('issues', [])}
                    if ext == 'xml' else _review_snapshot(original))
        if automatic or retry_parent or manual_retry_chain:
            snapshot['compare_existing'] = True
        outcome = compare_invoice_image(settings, data, ext, review=snapshot, **scope)
        if outcome.get('status') == 'completed' and on_validation:
            on_validation()
        if ext != 'xml':
            outcome = _validate_review(outcome, snapshot,
                                       compare_existing=bool(automatic or retry_parent or manual_retry_chain))
        elif outcome.get('status') == 'completed':
            outcome['proposal'] = {'cells': [], 'new_rows': [], 'xml_checks': outcome['proposal']['checks']}
        if outcome.get('status') == 'completed':
            proposal = outcome['proposal']
            outcome['fields'] = [entry['field'] for entry in [*proposal['cells'], *proposal['new_rows']]]
    else:
        outcome = compare_invoice_image(settings, data, ext, targets=fields,
                                        source_hints=_source_hints(original, fields), **scope)
        outcome = _validate_proposal(outcome, original.get('items') or [])
    finished = {**attempt, **outcome}
    cooldown = outcome.get('cooldown_seconds')
    if cooldown:
        finished['cooldown_until'] = (datetime.now(timezone.utc) + timedelta(seconds=cooldown)).isoformat()
    # Retry only within the original upload, with another durable reservation.
    # A long provider cooldown leaves the invoice immediately available locally.
    retry_chain_active = automatic or bool(retry_parent) or manual_retry_chain
    temporary_failure = _temporary_vision_failure(outcome)
    primary_retry = retry_chain_active and not retry_of and not fallback_of and temporary_failure
    select_fallback = (retry_chain_active and retry_of and not fallback_of and fallback_enabled
                       and temporary_failure)
    fallback_status = ('attempted' if fallback_of else 'selected' if select_fallback else
                       'disabled' if not fallback_enabled else 'manual_request' if not automatic else
                       'awaiting_primary_retry' if primary_retry else 'not_selected')
    finished['fallback_status'] = fallback_status
    _save_attempt(run, key, finished)
    db.commit()
    result = _response(finished)
    _vision_logger.log(
        logging.WARNING if outcome.get('status') == 'failed' else logging.INFO,
        'vision_outcome model=%s attempt=%d retry_count=%d transport_stage=%s http_status=%s status=%s reason=%s fallback=%s',
        log_model, attempt_number, attempt_number - 1, outcome.get('transport_stage'),
        outcome.get('http_status'), outcome.get('status'), outcome.get('reason'), fallback_status,
    )
    if primary_retry:
        sleep(1)
        continuation = request.model_copy(update={'retry_request_key': None}) if retry_parent else request
        return request_invoice_vision(db, continuation, settings=settings, storage_root=storage_root,
                                      load_invoice=load_invoice, user_id=user_id, get_revision=get_revision,
                                      automatic=automatic, on_dispatch=on_dispatch, on_validation=on_validation,
                                      retry_of=key, manual_retry_chain=manual_retry_chain or bool(retry_parent))
    if select_fallback:
        continuation = request.model_copy(update={'retry_request_key': None}) if retry_parent else request
        fallback_result = request_invoice_vision(db, continuation, settings=settings, storage_root=storage_root,
                                                 load_invoice=load_invoice, user_id=user_id,
                                                 get_revision=get_revision, automatic=automatic,
                                                 on_dispatch=on_dispatch, on_validation=on_validation,
                                                 fallback_of=key,
                                                 manual_retry_chain=manual_retry_chain or bool(retry_parent))
        if fallback_result.get('status') == 'deferred':
            return {**fallback_result, 'model': fallback_model, 'stage': 'model_fallback',
                    'fallback_status': 'blocked'}
        return fallback_result
    return result


def vision_rows(db, invoice_id):
    return db.scalars(select(InvoiceItem).where(InvoiceItem.invoice_id == invoice_id)
                      .order_by(InvoiceItem.line_no)).all()


def vision_revision(invoice, run, rows):
    snapshot = [invoice.id, run.id, invoice.updated_at, invoice.approval_status,
                invoice.validation_status, invoice.source_file.checksum_sha256,
                [(row.id, row.line_no, row.description, row.unit, row.quantity,
                  row.unit_price, row.amount) for row in rows]]
    return sha256(json.dumps(snapshot, default=str, ensure_ascii=False).encode()).hexdigest()


def _row_values(rows):
    keys = ('line_no', 'description', 'unit', 'quantity', 'unit_price', 'amount')
    return [{key: getattr(row, key) for key in keys} for row in rows]


def vision_detail(db, invoice, run, rows, *, editable, settings, storage_root):
    if not run or run.status != 'completed':
        return None
    original = run.extracted_json or {}
    metadata = original.get('_ocr') or {}
    allowed_formats = {'jpg', 'jpeg', 'png', *VISION_DOCUMENT_SCOPES}
    file_type = getattr(invoice.source_file, 'file_type', None)
    if metadata.get('source_format') not in allowed_formats and file_type not in allowed_formats:
        return None
    assistance = metadata.get('vision_assistance')
    revision = vision_revision(invoice, run, rows)
    status = 'available'
    ids = {row.line_no: row.id for row in rows}
    targets = []
    try:
        if original.get('document_type') != invoice.document_type:
            raise HTTPException(409, 'vision_targets_changed')
        if not editable:
            status = 'not_editable'
        elif (not settings.gemini_vision_enabled or settings.gemini_enabled
                or db.get_bind().dialect.name != 'postgresql'):
            status = 'disabled'
        else:
            root = storage_root()
            ext, data = (_read_source(invoice.source_file, root, documents=True) if file_type in VISION_DOCUMENT_SCOPES
                         else _read_source(invoice.source_file, root))
            preview = {'preview': True} if vision_uses_attestation(settings) else {}
            _, denied = vision_image_access(settings, data, ext, **preview, **_scope_arguments(settings, invoice, root))
            if denied:
                status = {
                    'vision_admin_scope_required': 'admin_scope_required',
                    'configuration_unapproved': 'configuration_unapproved',
                    'image_transfer_disabled': 'configuration_unapproved',
                }.get(denied.get('reason'), 'image_not_approved')
    except HTTPException as exc:
        status = 'stale' if exc.detail in ('stale_invoice_items', 'vision_targets_changed',
                                          'no_vision_targets') else 'source_unavailable'
    review_status = status
    has_targets = assistance is not None and not (isinstance(assistance, dict) and assistance.get('targets') == [])
    if editable and has_targets:
        try:
            saved = _saved_targets(assistance, ids)
            fields = [target['field'] for target in saved]
            _validate_targets(original, _row_values(rows), fields)
            _validate_document_snapshot(original, invoice, fields)
            targets = [{key: target[key] for key in ('field', 'line_no', 'evidence_state')}
                       | {'item_id': ids.get(target['line_no'])} for target in saved]
        except HTTPException:
            status = 'stale'
    attempts = [attempt for attempt in _attempts(run).values() if attempt.get('revision') == revision]
    latest = max(attempts, key=lambda attempt: attempt['reserved_at'], default=None)
    attempts_by_key = _attempts(run)
    if latest and latest['status'] == 'in_progress' and datetime.fromisoformat(
            latest['reserved_at']) < datetime.now(timezone.utc) - timedelta(minutes=1):
        latest = {**latest, 'status': 'deferred', 'reason': 'dispatch_unconfirmed'}
    latest_status = review_status if latest and latest.get('mode') == 'review' else status
    public_latest = _response(latest) if latest and latest_status == 'available' else None
    if public_latest is not None:
        public_latest['can_retry'] = bool(editable and vision_uses_system_policy(settings)
                                          and _retryable_review_chain(attempts_by_key, latest))
    attestation = {'sharing_terms_version': VISION_SHARING_TERMS_VERSION} if vision_uses_attestation(settings) else {}
    if file_type in VISION_DOCUMENT_SCOPES:
        attestation['sharing_scope'] = VISION_DOCUMENT_SCOPES[file_type]
    return {'version': 1, 'status': status, 'revision': revision, 'extraction_run_id': run.id, **attestation,
            'targets': targets, 'review_status': review_status,
            'latest': public_latest}


def _validate_review_selection(attempt, fields, rows, items, invoice, changes, supplemental, original=None):
    proposal = attempt['proposal']
    values = {entry['field']: entry for entry in proposal['cells']}
    additions = [row for row in proposal['new_rows'] if row['field'] in fields]
    row_indexes = {row.line_no: index for index, row in enumerate(rows)}
    snapshot = _review_snapshot(original or {}) if attempt.get('origin') in ('upload', 'retry') else None
    original_rows = {row['line_no']: row for row in snapshot['items']} if snapshot else {}
    if items is not None and len(items) != len(rows) + len(additions):
        raise HTTPException(409, 'vision_selection_changed')
    if additions and items is None:
        raise HTTPException(409, 'vision_selection_changed')
    for field in fields:
        if _NEW_ROW.fullmatch(field):
            if not any(row['field'] == field for row in additions):
                raise HTTPException(409, 'vision_selection_changed')
            continue
        entry = values.get(field)
        if not entry:
            raise HTTPException(409, 'vision_selection_changed')
        match = ITEM_FIELD.fullmatch(field)
        if match:
            index = row_indexes.get(int(match[1]))
            key = match[2]
            if items is None or index is None:
                raise HTTPException(409, 'vision_selection_changed')
            current, actual = getattr(rows[index], key), getattr(items[index], key)
        else:
            key = field
            current = supplemental.get(key) if key in _SUPPLEMENTAL else getattr(invoice, key)
            actual = changes.get(key)
        baseline = (original_rows.get(int(match[1]), {}).get(key) if match else snapshot['fields'].get(key)
                    ) if snapshot else None
        if (not _same_value(key, None if current == '' else current, None if baseline == '' else baseline)
                or not _same_value(key, actual, entry['normalized_value'])):
            raise HTTPException(409, 'vision_selection_changed')
    if additions:
        remaining = list(additions)
        existing = [*_row_values(rows), *(item.model_dump() for item in items[:len(rows)])]
        for item in items[len(rows):]:
            actual = item.model_dump()
            matching = [row for row in remaining if all(
                _same_value(key, actual[key], row['values'][key]) for key in _ROW_FIELDS)]
            if len(matching) != 1 or _duplicate_row(actual, existing):
                raise HTTPException(409, 'vision_selection_changed')
            remaining.remove(matching[0])
            existing.append(actual)


def validate_vision_selection(db, invoice, selection, items, *, changes=None, supplemental=None):
    run = db.scalar(select(ExtractionRun).where(ExtractionRun.invoice_id == invoice.id)
                    .order_by(ExtractionRun.id.desc()).limit(1).with_for_update()
                    .execution_options(populate_existing=True))
    rows = vision_rows(db, invoice.id)
    attempt = _attempts(run).get(selection.request_key) if run else None
    review = attempt and attempt.get('mode') == 'review'
    fields = selection.fields
    if (not attempt or invoice.validation_status == 'error'
            or (run.extracted_json or {}).get('document_type') != invoice.document_type
            or run.status != 'completed' or attempt.get('extraction_run_id') != run.id
            or attempt.get('status') != 'completed' or selection.revision != attempt.get('revision')
            or selection.revision != vision_revision(invoice, run, rows)
            or len(set(fields)) != len(fields) or not set(fields) <= set(attempt.get('fields', []))):
        raise HTTPException(409, 'vision_revision_changed')
    if review:
        return _validate_review_selection(attempt, fields, rows, items, invoice, changes or {}, supplemental or {},
                                          run.extracted_json)
    fields = _fields(selection)
    _validate_targets(run.extracted_json, _row_values(rows), fields)
    _validate_document_snapshot(run.extracted_json, invoice, fields)
    proposals = {entry['field']: entry for entry in attempt['proposal']['cells']}
    row_indexes = {row.line_no: index for index, row in enumerate(rows)}
    for field in fields:
        proposal = proposals.get(field)
        if not proposal or not proposal['value']:
            raise HTTPException(409, 'vision_selection_changed')
        expected = proposal.get('normalized_value', proposal['value']['value'].strip())
        match = ITEM_FIELD.fullmatch(field)
        if match:
            index = row_indexes.get(int(match[1]))
            key = match[2]
            if index is None or items is None or len(items) != len(rows):
                raise HTTPException(409, 'vision_selection_changed')
            actual = getattr(items[index], key)
            if key in _NUMERIC_FIELDS and _line_amount_conflicts(items[index].model_dump()):
                raise HTTPException(409, 'vision_selection_changed')
        else:
            key = field
            actual = (changes or {}).get(key)
        if not _same_value(key, actual, expected):
            raise HTTPException(409, 'vision_selection_changed')
