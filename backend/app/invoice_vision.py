"""On-demand, proposal-only Vision requests with a shared PostgreSQL ledger."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text

from .models import ExtractionRun, InvoiceItem
from .ocr_assistance import assess_vision_assistance
from .ocr_llm import (
    VISION_CELL_PROMPT_VERSION, _VISION_IMAGE_LIMIT, compare_invoice_image, vision_image_access,
)


class InvoiceVisionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    extraction_run_id: int = Field(gt=0, strict=True)
    fields: list[str] = Field(min_length=1, max_length=20)
    revision: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')


class InvoiceVisionSelection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_key: str = Field(pattern=r'^[0-9a-f]{64}$')
    revision: str = Field(pattern=r'^[0-9a-f]{64}$')
    fields: list[str] = Field(min_length=1, max_length=20)


_PROJECT_LOCK = 820261129
_PROJECT_USAGE = text("""
    SELECT count(*) FILTER (WHERE (attempt->>'reserved_at')::timestamptz > :minute),
           count(*) FILTER (WHERE (attempt->>'reserved_at')::timestamptz > :day),
           coalesce(bool_or((attempt->>'cooldown_until')::timestamptz > :now), false),
           coalesce(bool_or(attempt->>'status' = 'in_progress'
                            AND (attempt->>'reserved_at')::timestamptz > :active), false)
    FROM extraction_runs
    CROSS JOIN LATERAL jsonb_each(coalesce(cast(extracted_json AS jsonb)
        #> '{_ocr,vision_requests,attempts}', '{}'::jsonb)) AS attempts(key, attempt)
""")


_CELL_FIELD = re.compile(r'items\[([1-9][0-9]{0,5})\]\.(?:description|unit)')


def _fields(request):
    fields = sorted(request.fields)
    if len(set(fields)) != len(fields) or any(
            not _CELL_FIELD.fullmatch(field) for field in fields):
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
        match = _CELL_FIELD.fullmatch(field) if isinstance(field, str) else None
        if (not match or type(line) is not int or line != int(match[1])
                or line not in current_lines or field in seen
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


def _read_source(file, storage_root):
    ext = 'jpg' if file.file_type == 'jpeg' else file.file_type
    if ext not in ('jpg', 'png'):
        raise HTTPException(415, 'unsupported_vision_format')
    path = (storage_root / file.storage_key).resolve()
    if not path.is_relative_to(storage_root) or path.suffix.lower() not in ('.jpg', '.jpeg', '.png'):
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
    if original.get('document_type') != 'bill':
        raise HTTPException(409, 'unsupported_vision_document')
    ext, data = _read_source(invoice.source_file, root)
    if (original.get('_ocr') or {}).get('source_format') not in ({'jpg', 'jpeg'} if ext == 'jpg' else {'png'}):
        raise HTTPException(409, 'vision_source_format_changed')
    _validate_targets(original, _row_values(vision_rows(db, invoice.id)), fields)
    _, denied = vision_image_access(settings, data, ext)
    if denied:
        raise HTTPException(403, denied.get('reason', 'vision_disabled'))
    return run, ext, data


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
              'request_key', 'revision')
    return {**{key: attempt[key] for key in public if key in attempt}, 'reused': reused}


def request_invoice_vision(db, request, *, settings, storage_root, load_invoice, user_id, get_revision=None):
    fields = _fields(request)
    invoice = load_invoice()
    if not settings.gemini_vision_enabled:
        raise HTTPException(403, 'vision_disabled')
    if db.get_bind().dialect.name != 'postgresql':
        raise HTTPException(503, 'vision_shared_budget_unavailable')
    # Other Gemini paths do not write this ledger. Require this deployment to
    # reserve its Gemini project for on-demand Vision before allowing dispatch.
    if settings.gemini_enabled:
        raise HTTPException(503, 'vision_requires_exclusive_project_budget')
    run, ext, data = _load_request(db, invoice, request, fields, storage_root, settings)
    revision = get_revision(invoice, run) if get_revision else None
    if request.revision is not None and request.revision != revision:
        raise HTTPException(409, 'vision_revision_changed')
    key = _key(invoice.source_file.checksum_sha256, run.id, settings.gemini_vision_model, fields, revision)
    prior = _attempts(run).get(key)
    if prior:
        if (prior['status'] == 'in_progress'
                and datetime.fromisoformat(prior['reserved_at']) < datetime.now(timezone.utc) - timedelta(minutes=1)):
            return _response({**prior, 'status': 'deferred', 'reason': 'dispatch_unconfirmed'}, reused=True)
        return _response(prior, reused=True)
    now = datetime.now(timezone.utc)
    blocked = _reserve_project(db, settings, now)
    if blocked:
        return {'version': 1, 'status': 'deferred', 'reason': blocked, 'reused': False}
    attempt = {'version': 1, 'status': 'in_progress', 'reserved_at': now.isoformat(),
               'extraction_run_id': request.extraction_run_id, 'model': settings.gemini_vision_model,
               'prompt_version': VISION_CELL_PROMPT_VERSION, 'fields': fields, 'requested_by': user_id,
               'request_key': key, 'revision': revision}
    _save_attempt(run, key, attempt)
    db.commit()  # A durable reservation prevents redispatch after worker failure.

    try:
        invoice = load_invoice()
        run, ext, data = _load_request(db, invoice, request, fields, storage_root, settings)
        current_revision = get_revision(invoice, run) if get_revision else None
        if _key(invoice.source_file.checksum_sha256, run.id, settings.gemini_vision_model, fields, current_revision) != key:
            raise HTTPException(409, 'vision_source_changed')
    except HTTPException:
        # The reservation remains charged, but no approved image was dispatched.
        run = db.scalar(select(ExtractionRun).where(ExtractionRun.id == request.extraction_run_id)
                        .with_for_update().execution_options(populate_existing=True))
        if run is not None:
            _save_attempt(run, key, {**attempt, 'status': 'skipped', 'reason': 'request_no_longer_valid'})
            db.commit()
        raise

    outcome = compare_invoice_image(settings, data, ext, targets=fields)
    finished = {**attempt, **outcome}
    cooldown = outcome.get('cooldown_seconds')
    if cooldown:
        finished['cooldown_until'] = (datetime.now(timezone.utc) + timedelta(seconds=cooldown)).isoformat()
    _save_attempt(run, key, finished)
    db.commit()
    return _response(finished)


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
    if not run or run.status != 'completed' or invoice.document_type != 'bill':
        return None
    original = run.extracted_json or {}
    metadata = original.get('_ocr') or {}
    if metadata.get('source_format') not in ('jpg', 'jpeg', 'png'):
        return None
    assistance = metadata.get('vision_assistance')
    if not editable or assistance is None or (isinstance(assistance, dict) and assistance.get('targets') == []):
        return None
    revision = vision_revision(invoice, run, rows)
    status = 'available'
    ids = {row.line_no: row.id for row in rows}
    targets = []
    try:
        saved = _saved_targets(assistance, ids)
        _validate_targets(original, _row_values(rows), [target['field'] for target in saved])
        targets = [{key: target[key] for key in ('field', 'line_no', 'evidence_state')}
                   | {'item_id': ids[target['line_no']]} for target in saved]
        if (not settings.gemini_vision_enabled or settings.gemini_enabled
                or db.get_bind().dialect.name != 'postgresql'):
            status = 'disabled'
        else:
            ext, data = _read_source(invoice.source_file, storage_root())
            _, denied = vision_image_access(settings, data, ext)
            if denied:
                status = 'image_not_approved'
    except HTTPException as exc:
        status = 'stale' if exc.detail in ('stale_invoice_items', 'vision_targets_changed',
                                          'no_vision_targets') else 'source_unavailable'
    attempts = [attempt for attempt in _attempts(run).values() if attempt.get('revision') == revision]
    latest = max(attempts, key=lambda attempt: attempt['reserved_at'], default=None)
    if latest and latest['status'] == 'in_progress' and datetime.fromisoformat(
            latest['reserved_at']) < datetime.now(timezone.utc) - timedelta(minutes=1):
        latest = {**latest, 'status': 'deferred', 'reason': 'dispatch_unconfirmed'}
    public_latest = _response(latest) if latest and status == 'available' else None
    if public_latest is not None:
        public_latest.pop('model', None)
    return {'version': 1, 'status': status, 'revision': revision, 'extraction_run_id': run.id,
            'targets': targets,
            'latest': public_latest}


def validate_vision_selection(db, invoice, selection, items):
    run = db.scalar(select(ExtractionRun).where(ExtractionRun.invoice_id == invoice.id)
                    .order_by(ExtractionRun.id.desc()).limit(1).with_for_update()
                    .execution_options(populate_existing=True))
    rows = vision_rows(db, invoice.id)
    attempt = _attempts(run).get(selection.request_key) if run else None
    fields = _fields(selection)
    if (not attempt or invoice.document_type != 'bill' or invoice.validation_status == 'error'
            or run.status != 'completed' or attempt.get('extraction_run_id') != run.id
            or attempt.get('status') != 'completed' or selection.revision != attempt.get('revision')
            or selection.revision != vision_revision(invoice, run, rows)
            or items is None or len(items) != len(rows)
            or not set(fields) <= set(attempt.get('fields', []))):
        raise HTTPException(409, 'vision_revision_changed')
    _validate_targets(run.extracted_json, _row_values(rows), fields)
    proposals = {entry['field']: entry['value'] for entry in attempt['proposal']['cells']}
    for field in fields:
        line, key = field[6:].split('].')
        index = int(line) - 1
        proposal = proposals.get(field)
        if (index >= len(rows) or rows[index].line_no != int(line) or not proposal
                or getattr(items[index], key) != proposal['value'].strip()):
            raise HTTPException(409, 'vision_selection_changed')
