"""Plan local OCR review targets. This module performs no I/O or AI calls."""
from math import isfinite
import re


_IMAGE_FORMATS = {'jpg', 'jpeg', 'png'}
_ITEM_FIELDS = ('description', 'unit', 'quantity', 'unit_price', 'amount')
DOCUMENT_FIELDS = ('seller_name', 'invoice_number', 'invoice_date', 'total_amount')
ITEM_FIELD = re.compile(r'items\[([1-9][0-9]{0,5})\]\.(' + '|'.join(_ITEM_FIELDS) + ')')

_REVIEW_REASONS = {
    'unreadable': 'printed_cell_not_resolved_by_local_ocr',
    'conflict': 'local_ocr_candidates_disagree',
}


def valid_vision_field(field):
    return isinstance(field, str) and (field in DOCUMENT_FIELDS or ITEM_FIELD.fullmatch(field) is not None)


def _valid_box(box, size):
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return False
    if not all(type(value) in (int, float) and isfinite(value) for value in box):
        return False
    x0, y0, x1, y1 = box
    width, height = x1 - x0, y1 - y0
    return (0 <= x0 < x1 <= size[0] and 0 <= y0 < y1 <= size[1]
            and width >= 8 and height >= 8 and width * height <= 250_000)


def _source_region(page, boxes):
    if page.get('source') != 'image-ocr' or not page.get('coordinate_space'):
        return None
    size = page.get('raster_size')
    if (not isinstance(size, (list, tuple)) or len(size) != 2
            or not all(type(value) is int and value > 0 for value in size)):
        return None
    if not isinstance(boxes, list) or not 1 <= len(boxes) <= 2 or not all(_valid_box(box, size) for box in boxes):
        return None
    return {'page': page['page'], 'coordinate_space': page['coordinate_space'],
            'boxes': [list(box) for box in boxes], 'quality': 'position_supported'}


def _document_region(observation, pages):
    from .extraction import _plain, _spatial_lines

    def normalized(value):
        return ' '.join(_plain(value).replace('|', ' ').split())

    literals = set()
    for entry in observation.get('evidence', []):
        lines = entry.get('lines')
        if not lines or len(lines) != 1:
            continue
        line = normalized(lines[0])
        # A label by itself doesn't locate the printed value in an adjacent cell.
        if line and (entry.get('value') is not None
                     or re.search(r'[:：]\s*[\w\uFFFD]', line)):
            literals.add(line)
    if not literals:
        return None
    matches = []
    for page in pages.values():
        words = [(*entry['polygon'][0], *entry['polygon'][2], entry['text']) for entry in page.get('boxes', [])]
        for row in _spatial_lines(words):
            if normalized(' '.join(word[4] for word in row)) not in literals:
                continue
            bounds = [min(w[0] for w in row), min(w[1] for w in row),
                      max(w[2] for w in row), max(w[3] for w in row)]
            if region := _source_region(page, [bounds]):
                matches.append(region)
    return matches[0] if len(matches) == 1 else None


def assess_vision_assistance(fields, items, metadata):
    """Select bounded invoice fields with explicit local OCR review evidence."""
    result = {'version': 1, 'policy': 'retail_item_text', 'status': 'no_candidates',
              'targets': [], 'insufficient_evidence': []}
    if (metadata.get('used_pipeline') != 'current' or metadata.get('source_format') not in _IMAGE_FORMATS
            or fields.get('document_type') not in ('bill', 'einvoice', 'unknown')):
        return result

    retail = metadata.get('retail') or {}
    rows = retail.get('items', [])

    pages = {page['page']: page for page in (metadata.get('evidence') or {}).get('pages', [])
             if type(page.get('page')) is int and page['page'] > 0}
    active_lines = {item.get('line_no') for item in items}
    items_by_line = {item.get('line_no'): item for item in items}

    for field in DOCUMENT_FIELDS:
        key = 'payable_amount' if field == 'total_amount' else field
        observation = retail.get('fields', {}).get(key, {})
        state = observation.get('state')
        if state not in _REVIEW_REASONS or not observation.get('evidence'):
            continue
        candidate = {'field': field, 'line_no': None, 'evidence_state': state, 'reason': _REVIEW_REASONS[state]}
        if region := _document_region(observation, pages):
            result['targets'].append({**candidate, 'region': region})
        else:
            result['insufficient_evidence'].append({**candidate, 'blocker': 'no_usable_source_region'})

    for row in rows:
        line = row.get('line_no')
        for key in _ITEM_FIELDS:
            observation = row.get('cell_observations', {}).get(key, {})
            if not observation and row.get('source') == 'ruled-grid' and key in ('quantity', 'unit_price', 'amount'):
                literal, box = row.get('cells', {}).get(key, ('', None))
                if literal and box and items_by_line.get(line, {}).get(key) is None:
                    observation = {'state': 'unreadable', 'source_observed': True, 'boxes': [box]}
            state = observation.get('state')
            if state not in _REVIEW_REASONS or observation.get('source_observed') is not True:
                continue
            candidate = {'field': f'items[{line}].{key}', 'line_no': line,
                         'evidence_state': state, 'reason': _REVIEW_REASONS[state]}
            page = pages.get(row.get('page'), {})
            region = _source_region(page, observation.get('boxes'))
            if line not in active_lines or region is None:
                result['insufficient_evidence'].append({
                    **candidate, 'source_page': row.get('page'),
                    'blocker': 'row_not_available' if line not in active_lines else 'no_usable_source_region',
                })
            else:
                result['targets'].append({**candidate, 'region': region})

    if result['targets']:
        result['status'] = 'candidates_available'
    elif result['insufficient_evidence']:
        result['status'] = 'insufficient_evidence'
    elif rows and not any('cell_observations' in row for row in rows):
        result['status'] = 'not_assessed'
    return result
