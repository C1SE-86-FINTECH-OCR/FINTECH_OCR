"""Parser regressions, including selected evidence from the reported PDF."""
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.extraction import extract_fields, extract_line_items, _decimal_money, _extract_spatial_table_items
from app.invoice_financials import observe, party_name_literal
from app.ocr_pdf import _document_fields, _item_words
from app.tax_identity import tax_identity
from app.tax_verification import document_addresses, document_identity


@pytest.fixture
def ngoc_nghia_page():
    # Same PDF as ExtractionRun #12. Includes the two footer signatures that
    # share a visual row, with unrelated payment/contact lines omitted.
    path = Path(__file__).parent / 'fixtures' / 'ngoc_nghia_99959_header.json'
    if not path.is_file():
        pytest.skip('Private PDF OCR fixture is unavailable')
    fixture = json.loads(path.read_text(encoding='utf-8'))
    words = fixture['words']
    return {
        'page': 1, 'source': 'pdf-text', 'status': 'completed', 'raw_text': fixture['raw_text'],
        'boxes': [{'text': text, 'polygon': [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]}
                  for x0, y0, x1, y1, text in words],
    }, words


def test_ngoc_nghia_pdf_uses_visual_party_order_without_changing_invoice_rows(ngoc_nghia_page):
    page, words = ngoc_nghia_page
    signature_y = next(word[1] for word in words if word[4] == '(Seller)')
    signature = [word[4] for word in words if word[1] == signature_y]
    assert {'(Buyer)', '(Seller)'} <= set(signature)
    raw, fields, _ = _document_fields([page], 1, [])
    tax = tax_identity(raw, pages=[page], source_format='pdf')
    assert 'seller_address' not in document_addresses(raw)
    identity = document_identity(raw, fields, 'pdf', tax_evidence=tax, pdf_pages=[page])

    assert identity['seller_address'].startswith('Lô E2, Cụm Công nghiệp')
    assert identity['buyer_address'].startswith('Kiệt 407')
    assert identity['document_addresses']['seller_address']['source'] == 'pdf-layout'
    assert identity['seller_tax_code'] == '4000439404'
    assert identity['buyer_tax_code'] == '4001319501'
    assert any(candidate['role'] == 'software_provider' and candidate['value'] == '0101162173'
               for candidate in tax['candidates'])
    assert all(candidate['source'] == 'coordinates' for candidate in tax['roles']['buyer']['evidence'])
    assert fields['invoice_date'] == date(2026, 11, 13)
    assert fields['invoice_number'] == '99959'
    assert fields['invoice_symbol'] == '1C26TNN'
    assert fields['subtotal'] == Decimal('1766400')
    assert fields['vat_rate'] == Decimal('8')
    assert fields['vat_amount'] == Decimal('141312')
    assert fields['total_amount'] == Decimal('1907712')
    table_words = _item_words(words)
    rows = _extract_spatial_table_items(table_words)
    assert [row['amount'] for row in rows] == [Decimal(n) for n in ('276000','662400','0','828000','0')]
    assert raw == page['raw_text']


def test_ngoc_nghia_missing_buyer_mst_does_not_use_software_provider(ngoc_nghia_page):
    page, _ = ngoc_nghia_page
    page['raw_text'] = '\n'.join(line for line in page['raw_text'].splitlines() if '4001319501' not in line)
    page['boxes'] = [box for box in page['boxes'] if box['text'] != '4001319501']
    report = tax_identity(page['raw_text'], pages=[page], source_format='pdf')
    assert report['roles']['buyer']['value'] is None
    assert report['roles']['seller']['value'] == '4000439404'
    assert {candidate['role'] for candidate in report['candidates']
            if candidate['value'] == '0101162173'} == {'software_provider'}


def test_ngoc_nghia_conflicting_buyer_mst_in_same_region_requires_review(ngoc_nghia_page):
    page, _ = ngoc_nghia_page
    # Add one conflicting MST to the actual buyer block above the item header.
    code = '0123456789'
    x, y = 45, 270
    page['boxes'] += [
        {'text': 'MST:', 'polygon': [[x, y], [x + 24, y], [x + 24, y + 8], [x, y + 8]]},
        {'text': code, 'polygon': [[x + 30, y], [x + 90, y], [x + 90, y + 8], [x + 30, y + 8]]},
    ]
    report = tax_identity(page['raw_text'], pages=[page], source_format='pdf')
    assert report['roles']['buyer']['value'] is None
    assert report['roles']['buyer']['state'] == 'uncertain'
    assert report['requires_review']
    assert report['roles']['seller']['value'] == '4000439404'


def test_pdf_tax_summary_links_separate_visual_cells_and_preserves_printed_zero():
    def box(x, y, text):
        return {'text': text, 'polygon': [[x, y], [x + 45, y], [x + 45, y + 10], [x, y + 10]]}

    raw = 'Subtotal:\nVAT rate:\nVAT amount:\nTotal amount: 100'
    page = {'page': 1, 'raw_text': raw, 'boxes': [
        box(10, 20, 'Subtotal:'), box(90, 20, '100'),
        box(10, 35, 'VAT rate:'), box(90, 35, '0%'),
        box(10, 50, 'VAT amount:'), box(90, 50, '0'),
        box(10, 65, 'Invoice discount:'), box(90, 65, '0'),
        box(10, 80, 'Total amount:'), box(90, 80, '100'),
    ]}
    fields = _document_fields([page], 1, [])[1]
    assert [fields[key] for key in ('subtotal', 'vat_rate', 'vat_amount', 'total_amount')] == [100, 0, 0, 100]
    context = observe(raw, _decimal_money, {'pages': [page]})
    assert [entry['value'] for entry in context['observations']
            if entry['role'] == 'discount' and entry['scope'] == 'document'] == ['0']


def test_pdf_absent_vat_and_discount_remain_missing():
    raw = 'Subtotal: 100\nTotal amount: 100'
    _, fields, _ = _document_fields([{'page': 1, 'raw_text': raw}], 1, [])
    assert fields['subtotal'] == fields['total_amount'] == Decimal('100')
    assert fields['vat_rate'] is None and fields['vat_amount'] is None
    assert not any(entry['role'] == 'discount' for entry in observe(raw, _decimal_money)['observations'])


def test_pdf_tax_group_table_preserves_multiple_rates_without_selecting_one():
    raw = ('VAT rate (Thuế suất) | Taxable base | VAT amount (Tiền thuế GTGT)\n'
           '5% | 100 | 5\n8% | 200 | 16\nSubtotal: 300\nTotal amount: 321')
    findings = []
    _, fields, _ = _document_fields([{'page': 1, 'raw_text': raw}], 1, findings)
    assert fields['vat_rate'] is None and fields['vat_amount'] is None
    assert fields['subtotal'] == Decimal('300') and fields['total_amount'] == Decimal('321')
    assert {group['rate'] for group in observe(raw, _decimal_money)['tax_groups']} == {'5', '8'}
    assert any(finding.get('field') == 'vat_rate' and finding.get('requires_review') for finding in findings)


def test_pdf_tax_amount_conflict_between_text_and_layout_requires_review():
    page = {'page': 1, 'raw_text': 'VAT amount: 8\nTotal amount: 108', 'boxes': [
        {'text': 'VAT amount:', 'polygon': [[10, 20], [55, 20], [55, 30], [10, 30]]},
        {'text': '9', 'polygon': [[90, 20], [95, 20], [95, 30], [90, 30]]},
    ]}
    findings = []
    _, fields, _ = _document_fields([page], 1, findings)
    assert fields['vat_amount'] is None and fields['total_amount'] == Decimal('108')
    assert any(finding['code'] == 'PDF_FINANCIAL_SOURCE_CONFLICT'
               and finding['field'] == 'vat_amount' for finding in findings)


@pytest.mark.parametrize('vat_lines,code', [
    ('VAT amount: 8\nVAT amount: 9', 'PDF_FINANCIAL_SOURCE_CONFLICT'),
    ('VAT amount: unreadable', 'PDF_FINANCIAL_VALUE_AMBIGUOUS'),
])
def test_pdf_conflicting_or_unreadable_vat_is_not_derived(vat_lines, code):
    raw = f'Subtotal: 100\nVAT rate: 8%\n{vat_lines}\nTotal amount: 108'
    findings = []
    _, fields, _ = _document_fields([{'page': 1, 'raw_text': raw}], 1, findings)
    assert fields['vat_amount'] is None
    assert any(finding['code'] == code and finding.get('field') == 'vat_amount' for finding in findings)


def test_dual_party_row_before_table_still_blocks_layout_addresses(ngoc_nghia_page):
    page, words = ngoc_nghia_page
    signature_y = next(word[1] for word in words if word[4] == '(Seller)')
    # Move the very same labels into the party block, after the seller address.
    address_y = next(word[1] for word in words if word[4] == 'E2,')
    for box in page['boxes']:
        if box['polygon'][0][1] == signature_y:
            box['polygon'] = [[x, y - signature_y + address_y + 24] for x, y in box['polygon']]
    assert document_addresses(page['raw_text'], pdf_pages=[page]) == {}


def test_ngoc_nghia_date_does_not_use_different_signature_date(ngoc_nghia_page):
    page, _ = ngoc_nghia_page
    raw = page['raw_text'].replace('13/11/2026', '14/11/2026')
    assert extract_fields(raw, 'pdf')['invoice_date'] == date(2026, 11, 13)
    assert extract_fields(raw.replace('13 Tháng', '31 Tháng').replace('11 Năm', '02 Năm'),
                          'pdf')['invoice_date'] is None


def test_bilingual_word_date_is_not_taken_from_payment_or_reference():
    raw = ('Ngày thanh toán: 14/11/2026\nHóa đơn gốc:\n'
           'Ngày (date) 13 Tháng (month) 11 Năm (year) 2026')
    assert extract_fields(raw, 'pdf')['invoice_date'] is None


@pytest.mark.parametrize('conflict', ['second_address', 'unaligned'])
def test_pdf_layout_leaves_ambiguous_seller_address_empty(ngoc_nghia_page, conflict):
    page, _ = ngoc_nghia_page
    row = [box for box in page['boxes'] if 142 < box['polygon'][0][1] < 144]
    if conflict == 'second_address':
        # Use a second independently supported address in the same visual block.
        address = next(line for line in page['raw_text'].splitlines() if 'Lô' in line)
        page['raw_text'] += '\n' + address.replace('E2,', 'E3,')
        page['boxes'] += [
            {'text': box['text'].replace('E2,', 'E3,'),
             'polygon': [[x, y + 14] for x, y in box['polygon']]}
            for box in row
        ]
    else:
        for box in row:
            box['polygon'] = [[x + 35, y] for x, y in box['polygon']]
    assert 'seller_address' not in document_addresses(page['raw_text'], pdf_pages=[page])


def test_synthetic_pdf_header_preserves_identifiers_totals_and_five_items():
    # Invented document and values. This fixture does not reproduce the PDF
    # reported by the user or assert how its embedded text was read.
    raw = "\n".join([
        "HÓA ĐƠN GIÁ TRỊ GIA TĂNG",
        "Số (No.):",
        "000721",
        "Ký hiệu (Serial): X26TEST",
        "Ngày lập (Invoice date):",
        "09 tháng 10 năm 2026",
        "Đơn vị bán hàng: : Công ty Mẫu",
        "Mã số thuế: 0312345678",
        "Địa chỉ (Address): Lô 8, Cụm Công nghiệp Mẫu,",
        "Phường Mẫu, Thành phố Mẫu",
        "Đơn vị mua hàng: Công ty Thử",
        "Mã số thuế: 0123456789",
        "Dia ch1 (Address)",
        "Số 12 Đường Mẫu,",
        "Quận Mẫu",
        "Điện thoại: 123456789",
        "STT | Tên hàng hóa/dịch vụ | ĐVT | Số lượng | Đơn giá | Thành tiền",
        *(f"{i} | Mặt hàng {i} | Cái | 1 | 100 | 100" for i in range(1, 6)),
        "Tổng tiền thanh toán: 500",
    ])
    _, fields, _ = _document_fields([{'raw_text': raw, 'page': 1}], 1, [])
    addresses = document_addresses(raw)
    items = extract_line_items(b'', 'pdf', raw)
    assert fields['invoice_number'] == '000721'
    assert fields['invoice_symbol'] == 'X26TEST'
    assert fields['invoice_date'] == date(2026, 10, 9)
    assert party_name_literal(fields['seller_name']) == 'Công ty Mẫu'
    assert fields['seller_tax_code'] == '0312345678'
    assert fields['buyer_tax_code'] == '0123456789'
    assert fields['total_amount'] == Decimal('500')
    assert len(items) == 5 and all(item['amount'] == Decimal('100') for item in items)
    assert addresses['seller_address']['value'] == 'Lô 8, Cụm Công nghiệp Mẫu, Phường Mẫu, Thành phố Mẫu'
    assert addresses['buyer_address']['value'] == 'Số 12 Đường Mẫu, Quận Mẫu'
    assert len(addresses['buyer_address']['lines']) == 3


def test_ruled_pdf_table_extracts_paid_and_promotional_rows_without_inference():
    import fitz
    from app.ocr_pdf import _extract_pdf_grid_items

    with fitz.open() as pdf:
        page = pdf.new_page(width=600, height=500)
        x_edges = [30, 250, 320, 380, 470, 570]
        y_edges = [40, 80, 120, 160, 200]
        headers = ['Description', 'Unit', 'Quantity', 'Unit price', 'Amount']
        rows = [
            ['Sample oil 1', 'BOTTLE', '2', '100.000', '200.000'],
            ['Promotional goods', 'BOTTLE', '1', '', ''],
            ['Sample oil 2', 'BOTTLE', '3', '50.000', '150.000'],
        ]
        for y in y_edges:
            page.draw_line((x_edges[0], y), (x_edges[-1], y))
        for x in x_edges:
            page.draw_line((x, y_edges[0]), (x, y_edges[-1]))
        for row_index, row in enumerate([headers, *rows]):
            y = y_edges[row_index] + 25
            for column, value in enumerate(row):
                page.insert_text((x_edges[column] + 5, y), value, fontsize=9)
        result = _extract_pdf_grid_items(page)

    assert len(result) == 3
    assert result[0]['description'] == 'Sample oil 1'
    assert result[0]['amount'] == Decimal('200000')
    assert result[1] == {'line_no': 2, 'description': 'Promotional goods', 'unit': 'BOTTLE',
                         'quantity': Decimal('1'), 'unit_price': None, 'amount': None}
    assert result[2]['amount'] == Decimal('150000')

def test_reference_header_values_are_excluded_even_when_bilingual_or_wrapped():
    raw = ("HÓA ĐƠN ĐIỀU CHỈNH\nSố (No.): 000721\n"
           "Hóa đơn gốc:\nSố (No.):\n999999\n"
           "Ký hiệu (Invoice symbol): X26OLD\nNgày lập (Date):\n20/12/2025")
    fields = extract_fields(raw, 'pdf')
    assert fields['invoice_number'] == '000721'
    assert fields['invoice_date'] is None
    assert fields['invoice_symbol'] is None


def test_conflicting_or_unlinked_header_values_remain_empty():
    raw = ("Số (No.): 000721\nSố (No.): 000722\n"
           "Ngày lập (Date): 31/02/2026\nKý hiệu (Symbol):\fX26OTHER")
    fields = extract_fields(raw, 'pdf')
    assert [fields[key] for key in ('invoice_number', 'invoice_date', 'invoice_symbol')] == [None] * 3
    assert extract_fields('Số:\f99999', 'pdf')['invoice_number'] is None


@pytest.mark.parametrize('raw', [
    'Địa chỉ: Phường Mẫu',
    'Người bán: Công ty Mẫu\nĐịa chỉ: Phường Mẫu\nĐịa chỉ: Phường Khác',
    'Người bán: Công ty Mẫu | Người mua: Công ty Thử\nĐịa chỉ: Phường Mẫu',
    'Người bán: Công ty Mẫu\nSTT | Tên hàng\nĐịa chỉ: Phường Mẫu',
    'Người bán: Công ty Mẫu\nĐịa chỉ:\fPhường Mẫu',
])
def test_address_without_unique_party_and_source_is_omitted(raw):
    assert document_addresses(raw) == {}


@pytest.mark.parametrize('name', [
    ': Công ty Mẫu: Chi nhánh',
    '： Công ty Mẫu: Chi nhánh',
    'Tên công ty: : Công ty Mẫu: Chi nhánh',
    'Công ty Mẫu: Chi nhánh',
])
def test_name_cleanup_preserves_internal_punctuation(name):
    assert party_name_literal(name) == 'Công ty Mẫu: Chi nhánh'


def test_address_serialization_prefers_review_then_document_and_never_registry():
    from app.main import invoice_supplemental

    db = Mock()
    metadata = {
        'document_addresses': {'seller_address': {'value': 'Địa chỉ trên chứng từ'}},
        'tax_verification': {'comparisons': [
            {'field': 'address', 'observed': 'Địa chỉ OCR cũ', 'registered': 'Địa chỉ đăng ký'},
        ]},
    }
    db.scalars.return_value.all.return_value = []
    assert invoice_supplemental(db, 1, metadata)[0]['seller_address'] == 'Địa chỉ trên chứng từ'
    assert invoice_supplemental(db, 1, {'document_addresses': metadata['document_addresses'],
                                        'tax_verification': {'comparisons': []}})[0]['seller_address'] == 'Địa chỉ trên chứng từ'
    db.scalars.return_value.all.return_value = [SimpleNamespace(field_name='seller_address', new_value='Đã xác nhận')]
    assert invoice_supplemental(db, 1, metadata)[0]['seller_address'] == 'Đã xác nhận'
    db.scalars.return_value.all.return_value = []
    metadata['document_addresses'] = {}
    metadata['tax_verification']['comparisons'][0]['observed'] = None
    assert invoice_supplemental(db, 1, metadata)[0]['seller_address'] is None
