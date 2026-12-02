"""Plan local OCR review targets. This module performs no I/O or AI calls."""
from math import isfinite


_IMAGE_FORMATS = {'jpg', 'jpeg', 'png'}
_ITEM_FIELDS = ('description', 'unit')
_REVIEW_REASONS = {
    'unreadable': 'printed_cell_not_resolved_by_local_ocr',
    'conflict': 'local_ocr_candidates_disagree',
}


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


def assess_vision_assistance(fields, items, metadata):
    """Select bounded retail text cells with explicit local OCR review evidence."""
    result = {'version': 1, 'policy': 'retail_item_text', 'status': 'no_candidates',
              'targets': [], 'insufficient_evidence': []}
    if (metadata.get('used_pipeline') != 'current' or metadata.get('source_format') not in _IMAGE_FORMATS
            or fields.get('document_type') != 'bill'):
        return result

    rows = (metadata.get('retail') or {}).get('items', [])
    if rows and not any('cell_observations' in row for row in rows):
        result['status'] = 'not_assessed'
        return result

    pages = {page['page']: page for page in (metadata.get('evidence') or {}).get('pages', [])
             if type(page.get('page')) is int and page['page'] > 0}
    active_lines = {item.get('line_no') for item in items}
    for row in rows:
        line = row.get('line_no')
        for key in _ITEM_FIELDS:
            observation = row.get('cell_observations', {}).get(key, {})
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
    return result
