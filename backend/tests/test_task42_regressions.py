"""Task 4.2: desired contracts; known defects remain strict XFAIL, not PASS.

Synthetic fixtures only. No production database or live providers.
"""
from decimal import Decimal
from types import SimpleNamespace
import socket
import json
from pathlib import Path

import httpx
import pytest

from app import extraction, tax_verification
from app.ocr_runtime import extract_document
from tests.task42_baseline import outcome
from tests.test_mobile_upload import api_env


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    # api_env must always use SQLite for this task, even on a developer machine
    # that normally opts into the separate PostgreSQL integration suite.
    monkeypatch.delenv('FINTECH_OCR_ISOLATED_PG_URL', raising=False)
    connect=socket.socket.connect
    def local_only(sock,address):
        # Windows asyncio creates a loopback socketpair even for in-process ASGI.
        if isinstance(address,tuple) and address[0] in ('127.0.0.1','::1'):
            return connect(sock,address)
        pytest.fail('Unexpected external network call')
    monkeypatch.setattr(socket.socket,'connect',local_only)
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',
                        lambda *a,**k: pytest.fail('Unexpected live HTTP provider'))


def xml(total='200000'):
    return (f'<HDon><DLHDon><TTChung><SHDon>T42-1</SHDon><NLap>2026-11-30</NLap></TTChung>'
            '<NDHDon><NBan><Ten>SYNTHETIC ALPHA</Ten><MST>1234567890</MST></NBan>'
            '<NMua><Ten>SYNTHETIC BETA</Ten><MST>0987654321</MST></NMua>'
            '<DSHHDVu><HHDVu><THHDVu>TEST PRODUCT</THHDVu><DVTinh>unit</DVTinh><SLuong>4</SLuong>'
            '<DGia>50000</DGia><ThTien>200000</ThTien></HHDVu></DSHHDVu>'
            f'<TToan><TgTTTBSo>{total}</TgTTTBSo></TToan></NDHDon></DLHDon></HDon>').encode()


@pytest.mark.parametrize('truth,predicted,status', [(0,0,'correct'),(0,None,'missing'),
                         (None,0,'unsupported'),(None,'','absent_ok'),('1.25',Decimal('1.2500'),'correct')])
def test_scorer_never_confuses_absent_zero_or_decimal(truth,predicted,status):
    assert outcome(truth,predicted,'total_amount') == status


def test_seller_next_line():
    fields=extraction.extract_fields('Supplier:\nSYNTHETIC ALPHA\nTax code: 1234567890', 'png')
    assert fields['seller_name']=='SYNTHETIC ALPHA'


def test_two_columns_same_line():
    fields=extraction.extract_fields('Supplier: SYNTHETIC ALPHA   Buyer: SYNTHETIC BETA\n'
                                     'Tax code: 1234567890   Buyer tax code: 0987654321', 'png')
    assert (fields['seller_tax_code'],fields['buyer_tax_code'])==('1234567890','0987654321')


def test_date_after_line_24():
    fields=extraction.extract_fields('\n'.join(['Synthetic heading']*25+['Date: 30/11/2026']), 'png')
    assert str(fields['invoice_date'])=='2026-11-30'


@pytest.mark.parametrize('literal',[
    '0', '0.00'])
def test_zero_xml(literal):
    result=extract_document(xml(literal),'xml',allow_llm=False)
    assert result.fields['total_amount'] is not None
    assert Decimal(str(result.fields['total_amount']))==0


def test_xml_all_item_columns():
    result=extract_document(xml(),'xml',allow_llm=False)
    assert len(result.items)==1
    row=result.items[0]
    assert (row['unit'],row['quantity'],row['unit_price'])==('unit',Decimal(4),Decimal(50000))


def test_xml_separate_seller_and_buyer():
    fields=extract_document(xml(),'xml',allow_llm=False).fields
    assert (fields['seller_tax_code'],fields['buyer_tax_code'])==('1234567890','0987654321')


def test_retail_absent_tax_is_not_invalid_tax():
    invoice=SimpleNamespace(invoice_number='R-1', invoice_date='2026-11-30',seller_tax_code=None,
                            buyer_tax_code=None,total_amount=53000,subtotal=None,vat_amount=None,
                            vat_rate=None,document_type='bill')
    rules=extraction.validate(invoice,[])
    assert not any(not ok and code in ('TAX-CODE','BUYER-TAX','VAT-ARITH') for code,ok,_ in rules)


def test_retail_never_invents_tax_or_vat():
    fields=extraction.extract_fields('RECEIPT\nSYNTHETIC CAFE\nDate: 30/11/2026\nTotal: 53.000', 'png')
    assert fields['seller_tax_code'] is None and fields['buyer_tax_code'] is None
    assert fields['vat_amount'] is None


@pytest.mark.xfail(strict=True, raises=AssertionError, reason='T43: baseline supplies no discount/tax-group evidence; cannot infer the adjustment')
def test_discount_multirate_not_single_rate_arithmetic():
    # Source fixture: gross 200000, discount 20000, net bases 90000 at 8% and
    # 90000 at 10%; VAT 7200+9000=16200, total196200. No inferred adjustment.
    invoice=SimpleNamespace(invoice_number='D-1',invoice_date='2026-11-30',
        seller_tax_code='1234567890',buyer_tax_code='0987654321',subtotal=Decimal('200000'),
        vat_amount=Decimal('16200'),total_amount=Decimal('196200'),vat_rate=None)
    rules=extraction.validate(invoice,[{'amount':Decimal('200000')}])
    assert not any(code=='ARITH' and not ok for code,ok,_ in rules)


def test_provider_failure_does_not_mutate_extraction(monkeypatch):
    fields=extract_document(xml(),'xml',allow_llm=False).fields
    before=dict(fields)
    def unavailable(*a,**k):
        raise httpx.ConnectError('Synthetic provider outage')
    monkeypatch.setattr(tax_verification.httpx,'get',unavailable)
    result=tax_verification.verify_tax_code(fields['seller_tax_code'],refresh=True)
    assert result['status']=='unavailable'
    assert fields==before and Decimal(str(fields['total_amount']))==200000


def test_upload_chat_identity_parity():
    raw='Supplier:\nSYNTHETIC ALPHA\nTax code: 1234567890\nINVOICE'
    upload=extraction.extract_fields(raw, 'png')
    chat=tax_verification.document_identity(raw,upload,'png')
    assert upload['seller_name']==chat['seller_name']=='SYNTHETIC ALPHA'


def test_absent_tax_does_not_call_provider(monkeypatch):
    monkeypatch.setattr(tax_verification.httpx,'get',lambda *a,**k: pytest.fail('No MST must not query'))
    assert tax_verification.verify_tax_code(None)['status']=='invalid_or_missing_tax_code'


def test_upload_chat_use_seller_not_buyer_when_explicit(monkeypatch):
    fields=extract_document(xml(),'xml',allow_llm=False).fields
    chat=tax_verification.document_identity('INVOICE',fields,'xml')
    queried=[]
    def lookup(url,**kwargs):
        queried.append(str(url).rsplit('/',1)[-1])
        return httpx.Response(200,json={'code':'00','data':{'id':'1234567890',
            'name':'SYNTHETIC ALPHA','address':'Synthetic address'}},request=httpx.Request('GET',url))
    monkeypatch.setattr(tax_verification.httpx,'get',lookup)
    tax_verification._cache.clear()
    for source in (fields,chat):
        assert tax_verification.verify_tax_code(source['seller_tax_code'],refresh=True)['status']=='found'
    assert queried and set(queried)=={'1234567890'}
    assert fields['buyer_tax_code']=='0987654321'


def test_ground_truth_split_and_observation_contract():
    records=json.loads(Path(__file__).with_name('task42_ground_truth.json').read_text('utf-8'))
    digests=[r['sha256'] for r in records]
    assert len(digests)==len(set(digests))==7
    assert all(r['split']=='development' for r in records)
    # No claim of independent held-out evaluation for previously used layouts.
    assert all(r['source'] and len(r['sha256'])==64 for r in records)
    for record in records:
        for item in record['expected']['items']:
            assert all(key in item for key in ('description','unit','quantity','unit_price','amount'))


@pytest.mark.parametrize('literal',['200000','0.00'])
def test_upload_tax_outage_keeps_saved_ocr_and_api_result(api_env,monkeypatch,literal):
    from app import main
    from app.core import make_token
    client,users,_=api_env
    monkeypatch.setattr(main.settings,'ocr_pipeline','current')
    monkeypatch.setattr(main.settings,'ocr_invoice_gemini_enabled',False)
    monkeypatch.setattr(main.settings,'ocr_local_preview_enabled',False)
    queried=[]
    def unavailable(code,*args,**kwargs):
        queried.append(code)
        return {'tax_code':code,'status':'unavailable','source':'Isolated fixture only',
                'invoice_authenticity_verified':False}
    monkeypatch.setattr(main,'verify_tax_code',unavailable)
    headers={'Authorization':'Bearer '+make_token(users['employee1@phase2.test'],'employee')}
    response=client.post('/api/v1/invoices/upload',headers=headers,
                        files={'file':('task42-fixture.xml',xml(literal),'application/xml')})
    assert response.status_code==201
    uploaded=response.json()
    assert queried==['1234567890']
    for data in (uploaded,client.get('/api/v1/invoices/'+str(uploaded['id']),headers=headers).json()):
        assert Decimal(str(data['total_amount']))==Decimal(literal)
        assert data['seller_tax_code']=='1234567890'
        assert data['buyer_tax_code']=='0987654321'
        assert data['ocr']['tax_verification']['status']=='unavailable'
