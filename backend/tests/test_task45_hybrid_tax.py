"""Upload tax verification using isolated SQLite and explicit provider fixtures."""
import os
import socket
from decimal import Decimal
import httpx
import pytest
from app import main,tax_verification as tax
from app.core import make_token
from tests.test_mobile_upload import api_env
from tests.test_task42_regressions import xml
REAL_SUPPLEMENTARY=tax.supplementary_business


@pytest.fixture(autouse=True)
def isolated(monkeypatch,request):
    monkeypatch.delenv('FINTECH_OCR_ISOLATED_PG_URL',raising=False)
    tax._cache.clear();tax._business_cache.clear()
    if request.node.name!='test_live_public_company_upload':
        monkeypatch.setattr(httpx.HTTPTransport,'handle_request',lambda *a,**k:pytest.fail('Live HTTP forbidden'))
        monkeypatch.setattr(tax,'supplementary_business',lambda code:None)
    yield
    tax._cache.clear();tax._business_cache.clear()


def auth(users,role='employee1'):
    return {'Authorization':'Bearer '+make_token(users[role+'@phase2.test'],'employee' if role.startswith('employee') else role)}


def upload(client,users,data=None):
    return client.post('/api/v1/invoices/upload',headers=auth(users),
        files={'file':('synthetic.xml',data if data is not None else xml(),'application/xml')})


def found(code,name='SYNTHETIC ALPHA'):
    return {'status':'found','tax_code':code,'registered_name':name,'registered_address':'Test address',
        'source':'Isolated VietQR fixture','checked_at':'2026-11-30T00:00:00Z','invoice_authenticity_verified':False}


@pytest.mark.parametrize('status',['found','not_found','unavailable'])
def test_upload_preserves_ocr_and_uses_shared_context(api_env,monkeypatch,status):
    client,users,_=api_env
    monkeypatch.setattr(main,'verify_tax_code',lambda code,*a,**k:found(code) if status=='found' else {
        'status':status,'tax_code':code,'source':'Fixture','invoice_authenticity_verified':False})
    response=upload(client,users)
    assert response.status_code==201
    data=response.json();result=data['ocr']['tax_verification']
    assert result['status']==status and result['invoice_authenticity_verified'] is False
    assert Decimal(str(data['total_amount']))==200000
    assert data['seller_name']=='SYNTHETIC ALPHA'
    assert 'comparisons' in result and 'checked_at' in result


@pytest.mark.parametrize('error',[httpx.ReadTimeout('fixture'),httpx.ConnectError('fixture'),
    httpx.HTTPStatusError('fixture',request=httpx.Request('GET','https://example.invalid'),response=httpx.Response(429)),
    ValueError('fixture parser error')])
def test_provider_errors_are_not_not_found_or_upload_failure(api_env,monkeypatch,error):
    client,users,_=api_env
    def fail(*a,**k):raise error
    monkeypatch.setattr(main,'verify_tax_code',fail)
    response=upload(client,users)
    assert response.status_code==201
    data=response.json()
    assert data['ocr']['tax_verification']['status']=='unavailable'
    assert Decimal(str(data['total_amount']))==200000 and len(data['items'])==1


@pytest.mark.parametrize('value',[b'',b'12345O7890',b'012345678901'])
def test_no_tax_uncertain_or_personal_does_not_query(api_env,monkeypatch,value):
    client,users,_=api_env
    monkeypatch.setattr(main,'verify_tax_code',lambda *a,**k:pytest.fail('Unconfirmed ID must not query'))
    response=upload(client,users,xml().replace(b'1234567890',value))
    assert response.status_code==201
    assert Decimal(str(response.json()['total_amount']))==200000


def test_conflicting_sources_are_retained_without_overwriting_invoice(api_env,monkeypatch):
    client,users,_=api_env
    monkeypatch.setattr(main,'verify_tax_code',lambda code,*a,**k:found(code))
    monkeypatch.setattr(tax,'supplementary_business',lambda code:{'taxCode':code,'name':'DIFFERENT COMPANY',
        'address':'Another address','status':{'name':'Active'},'taxDepartment':{'name':'Fixture department'}})
    result=upload(client,users).json()
    tax_result=result['ocr']['tax_verification']
    assert result['seller_name']=='SYNTHETIC ALPHA'
    assert tax_result['source_conflicts']==['registered_name','registered_address']
    assert tax_result['overall_comparison']=='insufficient_data'
    assert tax_result['operating_status']=='Active' and len(tax_result['sources'])==2


def test_vietqr_cache_and_invalid_payload_cache(monkeypatch):
    calls=[]
    def get(url,**kwargs):
        calls.append(url)
        return httpx.Response(200,json={'code':'00','data':{'id':'1234567890','name':'ALPHA'}},request=httpx.Request('GET',url))
    monkeypatch.setattr(tax.httpx,'get',get)
    assert tax.verify_tax_code('1234567890')['status']=='found'
    assert tax.verify_tax_code('1234567890',refresh=True)['cached']
    assert len(calls)==1
    tax._cache.clear()
    monkeypatch.setattr(tax.httpx,'get',lambda url,**kw:httpx.Response(200,json={},request=httpx.Request('GET',url)))
    assert tax.verify_tax_code('1234567890')['status']=='unavailable'
    assert tax.verify_tax_code('1234567890')['cached']


def test_casso_cache_and_source_identity_mismatch(monkeypatch):
    calls=[]
    monkeypatch.setattr(tax,'_fetch_supplementary_business',lambda code:calls.append(code) or {'taxCode':code,'name':'ALPHA'})
    first=REAL_SUPPLEMENTARY('1234567890');second=REAL_SUPPLEMENTARY('1234567890')
    assert len(calls)==1 and first['_lookup_checked_at']==second['_lookup_checked_at']
    assert second['_lookup_cached'] is True
    monkeypatch.setattr(tax,'supplementary_business',lambda code:{'taxCode':'0987654321','name':'OTHER','status':'Active'})
    result=tax.verification_context({'seller_tax_code':'1234567890'},lookup=lambda code,*a,**k:found(code))
    assert result['source_conflicts']==['tax_code']
    assert result['operating_status'] is None and result['registered_name']=='SYNTHETIC ALPHA'


def test_edit_refresh_scope_and_manual_confirmation_roles(api_env,monkeypatch):
    client,users,_=api_env
    monkeypatch.setattr(main,'verify_tax_code',lambda code,*a,**k:found(code))
    created=upload(client,users).json();ident=created['id']
    assert client.put(f'/api/v1/invoices/{ident}',headers=auth(users),json={'seller_tax_code':'0987654321'}).status_code==200
    detail=client.get(f'/api/v1/invoices/{ident}',headers=auth(users)).json()
    assert detail['ocr']['tax_verification']['reason']=='invoice_identity_changed'
    queries=[]
    monkeypatch.setattr(tax,'verify_tax_code',lambda code,*a,**k:queries.append(code) or found(code,'NEW COMPANY'))
    refreshed=client.get(f'/api/v1/invoices/{ident}/tax-verification',headers=auth(users))
    assert refreshed.status_code==200 and queries==['0987654321']
    assert refreshed.json()['registered_name']=='NEW COMPANY'
    saved=client.get(f'/api/v1/invoices/{ident}',headers=auth(users)).json()
    assert saved['ocr']['tax_verification']['registered_name']=='NEW COMPANY'
    assert client.get(f'/api/v1/invoices/{ident}/tax-verification',headers=auth(users,'employee2')).status_code==404
    assert client.post(f'/api/v1/invoices/{ident}/lookup',headers=auth(users),json={'result':'verified'}).status_code==403


@pytest.mark.parametrize('role',['accountant','admin'])
def test_authorized_manual_confirmation_has_actor_time_and_history(api_env,monkeypatch,role):
    client,users,_=api_env
    monkeypatch.setattr(main,'verify_tax_code',lambda code,*a,**k:found(code))
    data=xml().replace(b'<SHDon>',b'<KHHDon>TEST26</KHHDon><SHDon>')
    created=upload(client,users,data).json()
    response=client.post(f"/api/v1/invoices/{created['id']}/lookup",headers=auth(users,role),
        json={'result':'not_found','note':'Synthetic manual declaration, not a live tax portal result'})
    assert response.status_code==200
    history=client.get(f"/api/v1/invoices/{created['id']}/lookups",headers=auth(users)).json()
    entries=history if isinstance(history,list) else history['items']
    assert entries[0]['checked_by']==users[role+'@phase2.test'] and entries[0]['checked_at']


def test_casso_timeout_does_not_erase_vietqr_or_ocr(api_env,monkeypatch):
    client,users,_=api_env
    monkeypatch.setattr(main,'verify_tax_code',lambda code,*a,**k:found(code))
    def fail(code):raise httpx.ReadTimeout('Fixture only')
    monkeypatch.setattr(tax,'supplementary_business',fail)
    data=upload(client,users).json()
    assert data['ocr']['tax_verification']['status']=='found'
    assert data['ocr']['tax_verification']['tax_department'] is None
    assert Decimal(str(data['total_amount']))==200000


@pytest.mark.skipif(os.environ.get('TASK45_LIVE')!='1',reason='Explicit opt-in; public business ID only')
def test_live_public_company_upload(api_env,monkeypatch):
    client,users,_=api_env
    monkeypatch.setattr(main.settings,'ocr_pipeline','current')
    monkeypatch.setattr(main.settings,'ocr_invoice_gemini_enabled',False)
    data=xml().replace(b'1234567890',b'3500806643')
    response=upload(client,users,data)
    assert response.status_code==201
    result=response.json()['ocr']['tax_verification']
    print('LIVE_PUBLIC_UPLOAD',{'status':result['status'],'source':result['source'],
        'supplementary':result.get('supplementary_source'),'operating_status_present':bool(result.get('operating_status')),
        'error_type':result.get('error_type'),'http_status':result.get('http_status'),'reason':result.get('reason')})
    assert result['status']=='found' and result['registered_name']
    assert Decimal(str(response.json()['total_amount']))==200000
