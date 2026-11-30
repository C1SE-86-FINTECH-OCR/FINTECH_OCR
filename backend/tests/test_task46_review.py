"""Human review against isolated SQLite; original OCR evidence stays immutable."""
from copy import deepcopy
from decimal import Decimal
import pytest
from sqlalchemy import select
from app import main,tax_verification
from app.core import make_token
from app.models import ExtractionRun,Invoice,InvoiceCorrection
from tests.test_mobile_upload import api_env
from tests.test_task42_regressions import xml,no_network


@pytest.fixture(autouse=True)
def local_providers(monkeypatch):
    monkeypatch.setattr(main.settings,'ocr_pipeline','current')
    monkeypatch.setattr(main.settings,'ocr_invoice_gemini_enabled',False)
    monkeypatch.setattr(main,'verify_tax_code',lambda code,*a,**k:{'status':'unavailable','source':'Fixture',
        'tax_code':code,'invoice_authenticity_verified':False})
    monkeypatch.setattr(tax_verification,'supplementary_business',lambda code:None)


def headers(users,role='employee1'):
    return {'Authorization':'Bearer '+make_token(users[role+'@phase2.test'],'employee' if role.startswith('employee') else role)}


def create(client,users):
    result=client.post('/api/v1/invoices/upload',headers=headers(users),files={'file':('fixture.xml',xml(),'application/xml')})
    assert result.status_code==201
    return result.json()


def test_edit_exact_zero_null_supplemental_fields_and_reopen_without_destroying_ocr(api_env):
    client,users,_=api_env; invoice=create(client,users); ident=invoice['id']
    with main.app.state.phase2_test_session() as db:
        run=db.scalar(select(ExtractionRun).where(ExtractionRun.invoice_id==ident))
        original,raw=deepcopy(run.extracted_json),run.raw_text
    body={'seller_name':'Reviewed company','seller_address':'Long address from document',
          'seller_tax_code':'0123456789','total_amount':'200000.01','subtotal':None,'vat_amount':'0',
          'discount_amount':'0','items':[{'description':'Reviewed item','unit':'job','quantity':'0',
                                       'unit_price':'50000.01','amount':'0'}]}
    saved=client.put(f'/api/v1/invoices/{ident}',headers=headers(users),json=body)
    assert saved.status_code==200
    reopened=client.get(f'/api/v1/invoices/{ident}',headers=headers(users)).json()
    assert reopened['seller_tax_code']=='0123456789' and reopened['seller_address']==body['seller_address']
    assert Decimal(reopened['discount_amount'])==0
    assert reopened['exact_values']['total_amount']=='200000.01' and reopened['exact_values']['subtotal'] is None
    assert Decimal(reopened['items'][0]['exact_values']['quantity'])==0
    assert reopened['items'][0]['exact_values']['unit_price']=='50000.01'
    with main.app.state.phase2_test_session() as db:
        run=db.scalar(select(ExtractionRun).where(ExtractionRun.invoice_id==ident))
        assert run.extracted_json==original and run.raw_text==raw
        changes=db.scalars(select(InvoiceCorrection).where(InvoiceCorrection.invoice_id==ident)).all()
        assert all(row.corrected_by==users['employee1@phase2.test'] and row.corrected_at for row in changes)
        assert {'seller_address','discount_amount','seller_tax_code'}.issubset({row.field_name for row in changes})


def test_review_confirmation_is_not_tax_verification_or_approval_and_edit_invalidates_it(api_env):
    client,users,_=api_env; ident=create(client,users)['id']
    result=client.put(f'/api/v1/invoices/{ident}',headers=headers(users),json={'confirm_extraction':True}).json()
    assert result['extraction_review']['state']=='reviewed'
    assert result['extraction_review']['confirmed_by']==users['employee1@phase2.test']
    assert result['approval_status']=='draft' and result['lookup_status']=='not_checked'
    edited=client.put(f'/api/v1/invoices/{ident}',headers=headers(users),json={'seller_name':'Changed again'}).json()
    assert edited['extraction_review']['state']=='not_confirmed'


@pytest.mark.parametrize('role',['employee2','accountant','admin'])
def test_edit_and_confirmation_permissions_are_enforced(api_env,role):
    client,users,_=api_env; ident=create(client,users)['id']
    result=client.put(f'/api/v1/invoices/{ident}',headers=headers(users,role),json={'confirm_extraction':True})
    assert result.status_code in (403,404)


def test_pending_invoice_locked_and_missing_required_total_cannot_submit(api_env):
    client,users,_=api_env; ident=create(client,users)['id']
    assert client.put(f'/api/v1/invoices/{ident}',headers=headers(users),json={'total_amount':None}).status_code==200
    assert client.post(f'/api/v1/invoices/{ident}/submit',headers=headers(users)).status_code==400
    assert client.put(f'/api/v1/invoices/{ident}',headers=headers(users),json={'total_amount':'0'}).status_code==200
    assert client.put(f'/api/v1/invoices/{ident}',headers=headers(users),json={'seller_tax_code':'not-a-tax-code'}).status_code==200
    assert client.post(f'/api/v1/invoices/{ident}/submit',headers=headers(users)).status_code==400
    assert client.put(f'/api/v1/invoices/{ident}',headers=headers(users),json={'seller_tax_code':'1234567890'}).status_code==200
    assert client.post(f'/api/v1/invoices/{ident}/submit',headers=headers(users)).status_code==200
    assert client.put(f'/api/v1/invoices/{ident}',headers=headers(users),json={'seller_name':'Should not save'}).status_code==400


def test_excess_decimal_precision_is_rejected_not_rounded(api_env):
    client,users,_=api_env; ident=create(client,users)['id']
    result=client.put(f'/api/v1/invoices/{ident}',headers=headers(users),json={'total_amount':'123.456'})
    assert result.status_code==422
    assert client.get(f'/api/v1/invoices/{ident}',headers=headers(users)).json()['total_amount']==200000


def test_current_financial_report_recomputed_without_rewriting_source(api_env):
    client,users,_=api_env
    data=xml().replace(b'<TToan>',b'<TToan><TgTCThue>200000</TgTCThue><TgTThue>0</TgTThue>')
    created=client.post('/api/v1/invoices/upload',headers=headers(users),files={'file':('fixture.xml',data,'application/xml')}).json()
    ident=created['id']
    with main.app.state.phase2_test_session() as db:
        original=deepcopy(db.scalar(select(ExtractionRun).where(ExtractionRun.invoice_id==ident)).extracted_json)
    edited=client.put(f'/api/v1/invoices/{ident}',headers=headers(users),json={'total_amount':'1'}).json()
    assert any(row['rule']=='ARITH' and row['status']=='mismatch' for row in edited['ocr']['verification_report']['financial']['checks'])
    with main.app.state.phase2_test_session() as db:
        assert db.scalar(select(ExtractionRun).where(ExtractionRun.invoice_id==ident)).extracted_json==original
