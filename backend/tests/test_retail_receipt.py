"""Retail regressions using transcribed or synthetic OCR evidence, without services."""
from datetime import date
from decimal import Decimal
import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from app.extraction import validate
from app.ocr_runtime import OCRResult, _complete_ocr_result, extract_document
from app.retail_receipt import _confirmed_description, _trim_vertical_rules, extract_retail
from app.retail_grid import reread_ruled_table


@pytest.mark.parametrize('price_literal,price', [('27.000', Decimal('27000')), ('', None)])
def test_ruled_grid_separates_price_sale_price_and_printed_summary(monkeypatch, price_literal, price):
    from app import extraction
    import pytesseract

    image = Image.new('L', (1000, 650), 255)
    draw = ImageDraw.Draw(image)
    vertical = (100, 150, 360, 430, 490, 570, 650, 745, 860)
    for y in (180, 225, 290, 335, 380, 425):
        draw.line((100, y, 860, y), fill=0, width=3)
    for x in vertical:
        draw.line((x, 180, x, 290 if x not in (100, 150, 745, 860) else 425), fill=0, width=3)
    file = BytesIO()
    image.save(file, format='PNG')
    page = {'page': 1, 'raster_size': [1000, 650], 'source': 'image-ocr', 'boxes': [
        {'polygon': [[x, y], [end, y], [end, y+17], [x, y+17]], 'text': label}
        for x, y, end, label in ((105, 195, 138, 'STT'), (170, 194, 201, 'Tên'),
                                  (207, 194, 247, 'hàng'), (770, 191, 830, 'Thành'),
                                  (110, 435, 270, 'Viết bằng chữ'))
    ]}
    monkeypatch.setattr(extraction, '_prepare_image', lambda source: source.copy())
    reads = iter(['STT', 'Tên hàng', 'DVT', 'SL', 'Đơn giá', 'Giảm giá', 'Giá bán', 'Thành tiền',
                  'Vòng gỗ', 'Cái', '1', price_literal, 'Vòng gỗ', '25.000',
                  'TỔNG TIỀN HÀNG', '25.000', 'CHIẾT KHẤU', '0', 'TỔNG CỘNG', '25.000'])
    monkeypatch.setattr(pytesseract, 'image_to_string', lambda *args, **kwargs: next(reads))
    data = file.getvalue()
    raw = 'CONG TY MAU\nsé: HD123321\nHOA DON BAN HANG'
    fields, items, retail, _ = extract_retail(
        raw, {'document_type': 'bill'}, [], [page], read_grid=lambda view: reread_ruled_table(data, view))
    assert fields['seller_name'] == 'CONG TY MAU'
    assert fields['invoice_number'] == 'HD123321'
    assert fields['total_amount'] == Decimal('25000') and fields['subtotal'] is None
    assert retail['fields']['discount_amount']['value'] == '0'
    assert items[0]['description'] == 'Vòng gỗ' and items[0]['unit_price'] == price
    assert retail['items'][0]['source'] == 'ruled-grid'


# Based on the user-supplied transcription. Separators are synthetic, not
# proof of how the original image's pixels or OCR boxes are actually laid out.
LAN_DUY_LINH_TEXT = """NPP LAN DUY LINH
89-91 Trường Chinh, Đà Nẵng
HÓA ĐƠN BÁN HÀNG
Mã hóa đơn: HD437593
Ngày: 25/11/2026 17:08
Khách hàng: 351 TRƯỜNG CHINH
Tên hàng | SL | ĐVT | Đơn giá | Thành tiền
Huda cao TT | 10 | Thùng | 268.000 | 2.680.000
Tổng cộng tiền hàng: 2.680.000
Giảm giá: 70.000
Thanh toán: 2.610.000"""


def test_retail_pipeline_maps_only_printed_value_roles():
    result = extract_document(b'', 'png', legacy_reader=lambda *_: (LAN_DUY_LINH_TEXT, 'fixture'), allow_llm=False)
    fields = result.fields
    retail = result.metadata['retail']
    assert fields['document_type'] == 'bill' and retail['version'] == 1
    assert fields['seller_name'] == 'NPP LAN DUY LINH'
    assert fields['invoice_number'] == 'HD437593'
    assert fields['invoice_date'] == date(2026, 11, 25)
    assert fields['buyer_name'] == '351 TRƯỜNG CHINH'
    assert fields['total_amount'] == Decimal('2610000')
    for key in ('subtotal', 'vat_rate', 'vat_amount', 'seller_tax_code', 'buyer_tax_code', 'invoice_symbol'):
        assert fields.get(key) is None
    optional = retail['fields']
    assert optional['seller_address']['value'] == '89-91 Trường Chinh, Đà Nẵng'
    assert optional['invoice_time']['value'] == '17:08'
    assert optional['goods_total']['value'] == '2680000'
    assert optional['discount_amount']['value'] == '70000'
    assert optional['paid_amount']['value'] is None
    assert optional['goods_total']['evidence'][0]['lines'] == ['Tổng cộng tiền hàng: 2.680.000']
    assert result.items == [{'line_no': 1, 'description': 'Huda cao TT', 'quantity': Decimal('10'),
                             'unit': 'Thùng', 'unit_price': Decimal('268000'), 'amount': Decimal('2680000')}]
    invoice = SimpleNamespace(**fields)
    checks = dict((code, passed) for code, passed, _ in validate(
        invoice, result.items, financial_context=result.metadata['financial_context']))
    assert checks['TOTAL']
    assert not {'TAX-CODE', 'BUYER-TAX', 'VAT-RATE'} & checks.keys()


def _retail(raw, pages=()):
    return extract_retail(raw, {'document_type': 'unknown'}, [], pages)


def test_titleless_bill_with_wrapped_name_and_combined_unit():
    text = ('Mã HĐ: B001\nNgày: 01/12/2026\nGiờ: 08:30\n'
            'Tên sản phẩm | SL / ĐVT | Đơn giá | Thành tiền\n'
            'Cà phê rang\nxay nguyên chất | 2 gói | 100 | 200\n'
            'Thanh toán: 200\nĐã thanh toán: 180')
    fields, rows, meta, _ = _retail(text)
    assert meta['classification'] == 'receipt_structure'
    assert rows[0]['description'] == 'Cà phê rang xay nguyên chất'
    assert rows[0]['quantity'] == 2 and rows[0]['unit'] == 'gói'
    assert fields['total_amount'] == 200
    assert meta['fields']['paid_amount']['value'] == '180'
    assert meta['fields']['invoice_time']['value'] == '08:30'


def test_pdf_or_image_box_columns_without_stt():
    def box(x, y, text):
        return {'text': text, 'polygon': [[x, y], [x+35, y], [x+35, y+12], [x, y+12]]}

    page = {'page': 1, 'boxes': [
        box(10, 20, 'Tên hàng'), box(180, 20, 'SL'), box(240, 20, 'Đơn giá'), box(320, 20, 'Thành tiền'),
        box(10, 40, 'Bánh'), box(180, 40, '2'), box(240, 40, '10'), box(320, 40, '20'),
        box(10, 60, 'Thanh toán:'), box(320, 60, '20'),
    ]}
    fields, rows, meta, _ = _retail('Hóa đơn bán lẻ\nMã HĐ: S023\nNgày: 01/12/2026', [page])
    assert fields['total_amount'] == 20
    assert rows[0]['amount'] == 20 and rows[0]['unit_price'] == 10
    assert meta['items'][0]['source'] == 'layout'


@pytest.mark.parametrize('payable,state', [
    ('Thanh toán: 90\nThanh toán: 95', 'conflict'),
    ('Thanh toán: 9?0', 'unreadable'),
    ('', 'not_observed'),
])
def test_payable_is_not_filled_from_goods_and_discount(payable, state):
    fields, _, meta, findings = _retail('Hóa đơn bán hàng\nTổng cộng tiền hàng: 100\nGiảm giá: 10\n' + payable)
    assert fields['total_amount'] is None and fields['subtotal'] is None
    assert meta['fields']['payable_amount']['state'] == state
    assert any(finding['requires_review'] for finding in findings)


def test_unreadable_item_cells_are_not_filled_by_multiplication():
    _, rows, meta, findings = _retail('Hóa đơn bán lẻ\nTên hàng | SL | Đơn giá | Thành tiền\n'
                                     'Bánh | 2 | 10 | ??\nThanh toán: 20')
    assert rows[0]['amount'] is None
    assert meta['items'][0]['state'] == 'unreadable'
    assert any(finding['code'] == 'RETAIL_ITEM_UNREADABLE' for finding in findings)


def test_einvoice_never_enters_retail_parser():
    assert extract_retail(LAN_DUY_LINH_TEXT, {'document_type': 'einvoice'}, [], []) is None


@pytest.fixture
def lan_duy_linh_actual_ocr():
    path = Path(__file__).parent / 'fixtures' / 'lan_duy_linh_ocr.json'
    if not path.is_file():
        pytest.skip('Private receipt OCR fixture is unavailable')
    data = json.loads(path.read_text(encoding='utf-8'))
    page = {'page': 1, 'source': 'image-ocr', 'coordinate_space': 'prepared raster pixels',
            'raster_size': [1600, 2127],
            'boxes': [{'text': text, 'polygon': [[x0,y0],[x1,y0],[x1,y1],[x0,y1]]}
                      for x0,y0,x1,y1,text in data['words']]}
    return data['raw_text'], [page]


def test_noisy_original_receipt_recovers_printed_header_and_summary(lan_duy_linh_actual_ocr):
    raw, pages = lan_duy_linh_actual_ocr
    assert len(pages[0]['boxes']) == 119
    assert next(index for index, line in enumerate(raw.splitlines()) if line == 'HOA DON BAN HANG') > 12
    fields, rows, meta, _ = _retail(raw, pages)
    assert fields['document_type'] == 'bill'
    assert fields['seller_name'] == 'NPP LAN DUY LINH'
    assert fields['invoice_number'] == 'HD437593'
    assert fields['invoice_date'] == date(2026, 11, 25)
    assert fields['subtotal'] is None and fields['total_amount'] == Decimal('2610000')
    assert meta['fields']['invoice_time']['value'] == '17:08'
    assert meta['fields']['buyer_name']['value'] == '351 TRUONG CHINH'
    assert meta['fields']['goods_total']['value'] == '2680000'
    assert meta['fields']['discount_amount']['value'] == '70000'
    assert len(rows) == 1 and rows[0]['quantity'] == 10 and rows[0]['amount'] == 2680000
    assert rows[0]['unit'] is None and rows[0]['unit_price'] is None
    assert rows[0]['description'].startswith('Huda') and 'Tt' in rows[0]['description']
    assert meta['items'][0]['state'] == 'unreadable'


def test_original_receipt_records_local_vision_review_targets(lan_duy_linh_actual_ocr):
    raw, pages = lan_duy_linh_actual_ocr

    def captured_reads(_requests):
        # The two crop views recorded during the local OCR check on this JPG.
        return {'description': ['Huda cao\n‘TT', '‘Huda cas\n‘TT'],
                'unit': ['Thing |', 'Thung'], 'unit_price': ['268,000', '268,000']}

    fields, rows, retail, findings = extract_retail(
        raw, {'document_type': 'bill'}, [], pages, read_cells=captured_reads)
    result = _complete_ocr_result(
        OCRResult(fields, rows, raw, 'image-ocr',
                  {'evidence': {'pages': pages}, 'retail': retail, 'findings': findings}),
        'current', source_format='jpg', allow_llm=False,
    )
    selection = result.metadata['vision_assistance']
    assert [(target['field'], target['evidence_state']) for target in selection['targets']] == [
        ('items[1].description', 'conflict'), ('items[1].unit', 'conflict'),
    ]
    assert all(target['region']['page'] == 1 for target in selection['targets'])
    assert result.fields['invoice_number'] == 'HD437593'
    assert result.fields['total_amount'] == Decimal('2610000')
    assert result.items[0]['unit_price'] == Decimal('268000')
    assert result.items[0]['unit'] is None


@pytest.mark.parametrize('price_reads,expected', [
    (['268,000', '268.000'], Decimal('268000')),
    (['268,000,', '268,000'], None),
    (['268,000', '268,100'], None),
    (['26,800', '26,800'], None),
])
def test_original_grid_uses_only_agreeing_position_bound_reads(lan_duy_linh_actual_ocr, price_reads, expected):
    raw, pages = lan_duy_linh_actual_ocr
    calls = []

    def read(requests):
        calls.append(requests)
        return {'description': ['Huda cag\nTT', 'Huda cag\n‘TT'], 'unit': ['Thùng', 'Thùng'],
                'unit_price': price_reads}

    _, rows, meta, _ = extract_retail(raw, {'document_type': 'bill'}, [], pages, read_cells=read)
    assert len(calls) == 1 and set(calls[0]) == {'description', 'unit', 'unit_price'}
    assert len(rows) == 1 and rows[0]['description'] == 'Huda cag TT'
    assert rows[0]['unit'] == 'Thùng' and rows[0]['unit_price'] == expected
    assert meta['items'][0]['crop_reads']['unit_price'] == price_reads


def test_agreeing_crop_views_do_not_replace_uncorroborated_words_across_lines():
    text, confirmed = _confirmed_description(['Huda cag', 'Tt'], ['Huda cao\nTepe', 'Huda cao\nTepe'])
    assert text == 'Huda cag Tt'
    assert not confirmed
    text, confirmed = _confirmed_description(['Huda cag', 'Tt'], ['Huda cao\n‘TT', '‘Huda cas\n‘TT'])
    assert text == 'Huda cag TT'
    assert not confirmed


def test_trim_only_outer_ruling_leaves_touching_interior_stroke_unchanged():
    with Image.new('L', (100, 45), 255) as crop:
        draw = ImageDraw.Draw(crop)
        draw.line((3, 0, 3, 44), fill=0)
        draw.line((96, 0, 96, 44), fill=0)
        # Joined strokes in the text region must not be erased as grid lines.
        draw.line((35, 8, 35, 40), fill=0)
        draw.line((35, 18, 43, 18), fill=0)
        with _trim_vertical_rules(crop) as trimmed:
            assert trimmed.size == (90, 45)
            assert trimmed.getpixel((30, 18)) == trimmed.getpixel((38, 18)) == 0


def test_titleless_receipt_can_activate_before_items_are_read():
    raw = 'AB1234\n25/11/2026 17:08\nTên hàng SL Giá\nThanh toán:\n100.000'
    fields, rows, meta, _ = _retail(raw)
    assert fields['invoice_number'] == 'AB1234' and fields['total_amount'] == 100000
    assert rows == [] and meta['classification'] == 'receipt_structure'
