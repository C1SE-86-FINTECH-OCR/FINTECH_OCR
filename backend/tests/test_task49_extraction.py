"""Source-independent regressions for observed parser/layout defects."""
from decimal import Decimal
from types import SimpleNamespace
import pytest
from app import extraction as e

def test_signatures_never_become_names_or_conflict_with_real_parties():
    raw='Đơn vị bán hàng: ALPHA\nNgười mua hàng: BETA\nSTT Tên hàng\nNgười mua hàng Người bán hàng\n(Ký, ghi rõ họ tên)'
    fields=e.extract_fields(raw,'png')
    assert fields['seller_name']=='ALPHA' and fields['buyer_name']=='BETA'
    assert e.extract_fields('Người bán hàng\nNgười mua hàng','png')['seller_name'] is None

def test_store_label_and_value_on_separate_lines():
    assert e.extract_fields('PHIẾU THANH TOÁN\nCửa hàng:\nNORTH MARKET\nNgày: 01/12/2026','png')['seller_name']=='NORTH MARKET'

@pytest.mark.parametrize('label',['Tổng cộng tiền thanh toán','Tổng tiền thanh toán','Tổng thanh toán','Tổng cộng thanh toán','Grand total'])
def test_payment_variants_keep_zero_and_missing_separate(label):
    assert e.extract_fields(label+':\n0','png')['total_amount']==Decimal('0')
    assert e.extract_fields(label+':','png')['total_amount'] is None

def test_split_identifier_and_rate_without_digit_invention():
    fields=e.extract_fields('HÓA ĐƠN GIÁ TRỊ GIA TĂNG\nSố:\n0000287\nThuế suất GTGT:\n10%','png')
    assert fields['invoice_number']=='0000287' and fields['vat_rate']==Decimal('10')

def test_retail_printed_table_cannot_pass_as_complete_without_items():
    invoice=SimpleNamespace(document_type='bill',invoice_number='R-17',invoice_date=None,
        seller_name='NORTH MARKET',seller_tax_code=None,buyer_tax_code=None,total_amount=Decimal('0'),
        subtotal=None,vat_amount=None,vat_rate=None,currency='VND')
    checks=e.validate(invoice,[],financial_context={'item_table_observed':True})
    assert any(code=='ITEM-EVIDENCE' and not passed for code,passed,_ in checks)

def test_spatial_rows_use_baseline_center_and_keep_two_rows_separate():
    words=[(10,10,90,30,'Product'),(200,13,230,28,'5'),(10,55,80,75,'Other'),(200,58,230,73,'2')]
    rows=e._spatial_lines(words)
    assert len(rows)==2 and [w[4] for w in rows[0]]==['Product','5']

def test_role_words_inside_names_do_not_create_new_party_regions():
    fields=e.extract_fields('Supplier: Example Supplier\nTax code: 0123456789\nBuyer: Example Buyer\nTax code: 0987654321','png')
    assert fields['seller_name']=='Example Supplier' and fields['buyer_name']=='Example Buyer'
    assert fields['seller_tax_code']=='0123456789' and fields['buyer_tax_code']=='0987654321'

def test_nested_store_name_is_not_a_second_label():
    assert e.extract_fields('Đơn vị bán hàng: Cửa hàng thương mại','png')['seller_name']=='Cửa hàng thương mại'

def test_unknown_document_still_requires_review():
    invoice=SimpleNamespace(document_type='unknown',invoice_number='X-12',invoice_date=None,
        seller_name='Example',seller_tax_code=None,buyer_tax_code=None,total_amount=Decimal('0'),
        subtotal=None,vat_amount=None,vat_rate=None,currency='VND')
    assert any(code=='DOCUMENT-TYPE' and not passed for code,passed,_ in e.validate(invoice,[]))

def test_unsupported_rate_policy_is_separate_from_correct_arithmetic():
    invoice=SimpleNamespace(document_type='einvoice',invoice_number='X-12',invoice_date=None,
        seller_tax_code='0123456789',buyer_tax_code=None,total_amount=Decimal('107'),
        subtotal=Decimal('100'),vat_amount=Decimal('7'),vat_rate=Decimal('7'),currency='VND')
    checks={code:passed for code,passed,_ in e.validate(invoice,[{'description':'Example','amount':Decimal('100')}])}
    assert checks['VAT-RATE'] is False and checks['VAT-ARITH'] is True
