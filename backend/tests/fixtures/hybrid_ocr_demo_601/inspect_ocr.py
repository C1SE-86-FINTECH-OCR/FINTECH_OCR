"""Read the two generated fixture images with the project's local current OCR pipeline."""
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[2]
IMAGE_NAMES = ('demo_601_clear.png', 'demo_601_ambiguous.png')
CELL_KEYS = ('description', 'unit')


def inspect_image(path, extract_document):
    result = extract_document(path.read_bytes(), 'png', pipeline='current', allow_llm=False)
    metadata = result.metadata or {}
    assistance = metadata.get('vision_assistance') or {}
    retail = metadata.get('retail') or {}
    observations = {
        (row.get('line_no'), key): observation
        for row in retail.get('items', [])
        for key, observation in (row.get('cell_observations') or {}).items()
        if key in CELL_KEYS
    }
    targets = []
    for target in assistance.get('targets', []):
        key = target['field'].rsplit('.', 1)[-1]
        observation = observations.get((target['line_no'], key), {})
        targets.append({**target, 'source_observed': observation.get('source_observed')})

    document_type = result.fields.get('document_type')
    if targets:
        reason = None
    elif document_type != 'bill':
        reason = 'document_not_recognized_as_bill'
    elif not result.items:
        reason = 'no_extracted_item_rows'
    elif not retail:
        reason = 'no_retail_metadata'
    elif not observations:
        reason = 'no_item_cell_observations'
    elif assistance.get('insufficient_evidence'):
        reason = 'review_candidates_without_usable_source_region_or_row'
    else:
        reason = 'no_eligible_unreadable_or_conflicting_cells'
    return {
        'image': path.name,
        'document_type': document_type,
        'vision_assistance': {'status': assistance.get('status'), 'targets': targets,
                              'insufficient_evidence': assistance.get('insufficient_evidence', [])},
        'items': [{
            'line_no': item.get('line_no'),
            'description': item.get('description'),
            'unit': item.get('unit'),
            'cell_observations': {key: observations.get((item.get('line_no'), key)) for key in CELL_KEYS},
        } for item in result.items],
        'no_target_reason': reason,
    }


def main():
    paths = [HERE / name for name in IMAGE_NAMES]
    missing = [path.name for path in paths if not path.is_file()]
    if missing:
        raise SystemExit(f'Generate the fixture images first. Missing: {", ".join(missing)}')
    sys.path.insert(0, str(BACKEND))
    from app.ocr_runtime import extract_document

    sys.stdout.reconfigure(encoding='utf-8')
    for path in paths:
        report = inspect_image(path, extract_document)
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
