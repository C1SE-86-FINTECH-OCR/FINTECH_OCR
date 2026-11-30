"""Adaptive parser contracts on synthetic sources; no external providers/real DB."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app import extraction
from app.ocr_runtime import extract_document
from tests.test_task42_regressions import no_network, xml


def word(x,y,text,width=45):
    return (x,y,x+width,y+12,text)


def test_two_party_columns_have_independent_generic_tax_labels():
    words=[word(10,10,'Supplier:'),word(80,10,'ALPHA'),word(310,10,'Buyer:'),word(380,10,'BETA'),
           word(10,35,'Tax code:'),word(100,35,'1234567890',100),
           word(310,35,'Tax code:'),word(400,35,'0987654321',100)]
    fields=extraction.spatial_party_fields(words)
    assert fields['seller_tax_code']=='1234567890'
    assert fields['buyer_tax_code']=='0987654321'
    assert fields['seller_name']=='ALPHA' and fields['buyer_name']=='BETA'


def test_borderless_table_without_row_numbers_and_wrapped_description():
    words=[word(10,10,'Description'),word(180,10,'Unit'),word(260,10,'Qty'),
           word(330,10,'Unit'),word(380,10,'price'),word(470,10,'Amount'),
           word(10,40,'Service'),word(180,40,'job'),word(260,40,'1.5'),
           word(330,40,'100.000'),word(470,40,'150.000'),word(10,58,'continuation'),
           word(10,85,'Total amount: 150.000',250),word(10,105,'Footer note')]
    rows=extraction._extract_spatial_table_items(words)
    assert len(rows)==1
    assert rows[0]['description']=='Service continuation'
    assert rows[0]['quantity']==Decimal('1.5') and rows[0]['amount']==150000


def test_structured_xml_decimal_and_observed_tax_cells():
    data=xml().replace(b'<SLuong>4</SLuong>',b'<SLuong>1.234</SLuong>').replace(
        b'<DGia>50000</DGia>',b'<DGia>50000.25</DGia><TSuat>8</TSuat><TThue>16000</TThue>')
    result=extract_document(data,'xml',allow_llm=False)
    assert result.items[0]['quantity']==Decimal('1.234')
    assert result.items[0]['unit_price']==Decimal('50000.25')
    assert result.metadata['item_tax_observations'][0]['vat_rate']==8
    assert result.metadata['field_observations']['total_amount']['state']=='extracted'


def test_zero_printed_and_blank_are_different():
    assert extraction.extract_fields('Total: 0','png')['total_amount']==0
    assert extraction.extract_fields('Total:','png')['total_amount'] is None
    assert extraction._xml_decimal('1.234','unit_price') is None
    assert extraction._xml_decimal('1.234','quantity',quantity=True)==Decimal('1.234')


def test_payment_date_is_not_issued_date():
    fields=extraction.extract_fields('Payment date: 01/12/2026\nDate: 30/11/2026','pdf')
    assert str(fields['invoice_date'])=='2026-11-30'


def test_discount_and_two_vat_groups_require_actual_source_context():
    invoice=SimpleNamespace(invoice_number='D-1',invoice_date='2026-11-30',document_type='einvoice',
        seller_tax_code='1234567890',buyer_tax_code='0987654321',subtotal=Decimal('200000'),
        vat_amount=Decimal('16200'),total_amount=Decimal('196200'),vat_rate=None)
    context={'adjustment_observed':True,'observations':[
        {'role':'gross','value':'200000','scope':'document','page':1,'line':0},
        {'role':'discount','value':'20000','scope':'document','page':1,'line':1}],
        'tax_groups':[{'base':'90000','tax':'7200','rate':'8','page':1,'line':2},
                      {'base':'90000','tax':'9000','rate':'10','page':1,'line':3}]}
    rows=[{'amount':Decimal('200000')}]
    before=vars(invoice).copy()
    checks=extraction.validate(invoice,rows,financial_context=context)
    assert all(ok for _,ok,_ in checks)
    assert vars(invoice)==before
    context['tax_groups'][1]['tax']='10000'
    assert any(code=='VAT-ARITH' and not ok for code,ok,_ in extraction.validate(invoice,rows,financial_context=context))
    assert any(code=='ARITH' and not ok for code,ok,_ in extraction.validate(invoice,rows))


def test_retail_without_tax_does_not_get_missing_vat_warnings():
    invoice=SimpleNamespace(invoice_number=None,invoice_date=None,document_type='bill',
        seller_tax_code=None,buyer_tax_code=None,subtotal=None,vat_amount=None,vat_rate=None,total_amount=0)
    checks=extraction.validate(invoice,[])
    assert all(ok for _,ok,_ in checks)


def test_invalid_total_is_a_warning_not_a_validator_crash():
    invoice=SimpleNamespace(invoice_number=None,invoice_date=None,document_type='bill',
        seller_tax_code=None,buyer_tax_code=None,subtotal=None,vat_amount=None,vat_rate=None,total_amount=Decimal('NaN'))
    assert any(code=='TOTAL' and not ok for code,ok,_ in extraction.validate(invoice,[]))


def test_money_preserves_historical_cents_and_non_invoice_has_no_seller():
    assert extraction.money('20.000.000,01')==Decimal('20000000.01')
    assert extraction.extract_fields('LỊCH BẢO TRÌ\nKiểm tra áp suất tại tầng 3','png')['seller_name'] is None


def test_xml_adjustment_is_not_a_product_row():
    data=xml().replace(b'TEST PRODUCT',b'Discount')
    result=extract_document(data,'xml',allow_llm=False)
    assert result.items==[]
    assert 'Discount' in result.raw_text
