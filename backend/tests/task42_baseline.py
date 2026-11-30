"""Local-only Task 4.2 measurement; no predictions or private documents are saved.

Run from backend: .venv/Scripts/python.exe -m tests.task42_baseline
The existing synthetic frozen set is DEVELOPMENT data, not independent held-out.
Ground truth: original drawing inputs or native synthetic PDF text, visually
checked against the source documents (including both pages). Null means absent here;
unreadable/unreviewed documents are excluded, never converted to absent labels.
"""
import hashlib
import json
import socket
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from app.ocr_runtime import extract_document

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / 'Resources/PaddleOCR/frozen_test'
FIELDS = ('seller_name', 'seller_tax_code', 'buyer_tax_code', 'invoice_date',
          'invoice_number', 'total_amount', 'subtotal', 'vat_amount')
ITEMS = ('description', 'unit', 'quantity', 'unit_price', 'amount')
NUMBERS = {'total_amount', 'subtotal', 'vat_amount', 'quantity', 'unit_price', 'amount'}
GROUND_TRUTH = Path(__file__).with_name('task42_ground_truth.json')


def normalized(value, field):
    if value is None or value == '':
        return None
    if field in NUMBERS:
        return Decimal(str(value))
    return ' '.join(unicodedata.normalize('NFC', str(value)).casefold().split())


def outcome(expected, actual, field):
    expected, actual = normalized(expected, field), normalized(actual, field)
    if expected is None:
        return 'absent_ok' if actual is None else 'unsupported'
    if actual is None:
        return 'missing'
    return 'correct' if expected == actual else 'wrong'


def inventory():
    """SHA dedup across the known sample roots only, excluding venv/model assets."""
    hashes = defaultdict(list)
    for folder in (DATA, ROOT/'backend/uploads', ROOT/'backend/uploads_tax_verification_test'):
        if folder.exists():
            for path in sorted(folder.iterdir()):
                if path.is_file() and path.suffix.lower() in ('.pdf', '.png', '.jpg', '.jpeg', '.xml'):
                    hashes[hashlib.sha256(path.read_bytes()).hexdigest()].append(path)
    return hashes


def measure():
    manifest = json.loads(GROUND_TRUTH.read_text('utf-8'))
    available = inventory()
    scores = defaultdict(lambda: defaultdict(Counter))
    seconds, extra_rows, swaps = [], 0, 0
    seen = set()
    for row in manifest:
        paths = available.get(row['sha256'], [])
        if not paths:
            print(json.dumps({'document':row['document_id'], 'status':'BLOCKED_SOURCE_NOT_AVAILABLE'}))
            continue
        path = paths[0]
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest in seen:
            raise AssertionError('Duplicate content in scored set')
        seen.add(digest)
        truth = row['expected']
        group = ('non_invoice' if truth['document_type'] == 'unknown' else
                 'with_tax' if truth['seller_tax_code'] is not None else 'without_tax')
        start = perf_counter()
        # Fail closed: accidental provider calls cannot leave the process.
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('Network forbidden in baseline')):
            result = extract_document(data, path.suffix[1:], pipeline='current',
                                      allow_llm=False, development_preview=False)
        elapsed = perf_counter()-start
        seconds.append(elapsed)
        for field in FIELDS:
            status = outcome(truth[field], result.fields.get(field), field)
            scores[group][field][status] += 1
            scores['all'][field][status] += 1
        for i, expected in enumerate(truth['items']):
            actual = result.items[i] if i < len(result.items) else {}
            for field in ITEMS:
                status = outcome(expected.get(field), actual.get(field), field)
                scores[group]['item.'+field][status] += 1
                scores['all']['item.'+field][status] += 1
        extra_rows += max(0, len(result.items)-len(truth['items']))
        for target, other in [('seller_tax_code','buyer_tax_code'), ('buyer_tax_code','seller_tax_code')]:
            if (truth.get(other) is not None and truth.get(target) != truth[other]
                    and normalized(result.fields.get(target), target) == normalized(truth[other], target)):
                swaps += 1
        print(json.dumps({'document':row['document_id'], 'group':group, 'seconds':round(elapsed,3),
                          'expected_rows':len(truth['items']), 'actual_rows':len(result.items)}, ensure_ascii=False))
    payload = {'scores':scores, 'measured_documents':len(seconds),
               'mean_seconds':sum(seconds)/len(seconds) if seconds else None,
               'extra_rows':extra_rows, 'party_swaps':swaps,
               'comparison':'NFC/case/whitespace only; exact Decimal; rows by source order',
               'split':'development only; held-out unavailable'}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return payload


if __name__ == '__main__':
    counts = inventory()
    print(json.dumps({'instances':sum(map(len, counts.values())), 'unique':len(counts)}))
    measure()
