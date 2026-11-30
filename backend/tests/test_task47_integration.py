"""Real local OCR and shared Web/Mobile backend, isolated SQLite/providers."""
from io import BytesIO
from decimal import Decimal
import httpx
import pytest
import fitz
from PIL import Image,ImageDraw,ImageFont
from fastapi.testclient import TestClient
from app import main
from app.core import make_token
from app.mobile_gateway import GatewayConfig,create_gateway
from tests.test_mobile_upload import api_env
from tests.test_task42_regressions import no_network,xml


def token(users,role):
    return {'authorization':'Bearer '+make_token(users[role+'@phase2.test'],'employee' if role.startswith('employee') else role)}


def source(kind):
    if kind in ('xml','uncertain','provider_error'):
        return xml().replace(b'1234567890',b'12345O7890') if kind=='uncertain' else xml(), 'xml','application/xml'
    lines=['VAT INVOICE','Supplier: ALPHA COMPANY','Tax ID: 0123456789',
           'Buyer: BETA COMPANY','Tax ID: 0987654321','Invoice No: TEST-2026','Date: 30/11/2026',
           'STT | Description | Unit | Qty | Unit price | Amount','1 | Service | job | 4 | 25000 | 100000',
           'Subtotal: 100000','VAT amount: 0','Total amount: 100000']
    if kind=='no_tax':lines=['RECEIPT','ALPHA COMPANY','Receipt No: BILL-2026','Date: 30/11/2026','Service 100000','Total: 100000']
    if kind=='bill_vn':lines=['PHIEU THANH TOAN','ALPHA COMPANY','Ngay: 30/11/2026','Dich vu 100000','Tong cong: 100000']
    if kind=='pdf':
        with fitz.open() as document:
            page=document.new_page();page.insert_text((30,40),'\n'.join(lines),fontsize=12)
            return document.tobytes(),'pdf','application/pdf'
    image=Image.new('RGB',(1600,1050),'white');draw=ImageDraw.Draw(image);font=ImageFont.load_default(size=30)
    for n,line in enumerate(lines):draw.text((30,30+n*72),line,font=font,fill='black')
    output=BytesIO();extension='jpg' if kind=='jpg' else 'png'
    image.save(output,format='JPEG' if extension=='jpg' else 'PNG')
    return output.getvalue(),extension,'image/jpeg' if extension=='jpg' else 'image/png'


@pytest.mark.parametrize('kind',['xml','pdf','jpg','png','no_tax','bill_vn','uncertain','provider_error'])
def test_mobile_upload_web_edit_reopen_submit_and_reviewer_access(api_env,monkeypatch,tmp_path,kind):
    backend,users,password=api_env
    monkeypatch.setattr(main.settings,'ocr_pipeline','current')
    monkeypatch.setattr(main.settings,'ocr_invoice_gemini_enabled',False)
    queries=[]
    def provider(code,name=None,**kwargs):
        queries.append(code)
        if kind=='provider_error':raise httpx.ReadTimeout('Isolated provider error')
        return {'tax_code':code,'status':'found','source':'Isolated fixture','registered_name':name or 'ALPHA',
                'invoice_authenticity_verified':False}
    monkeypatch.setattr(main,'verify_tax_code',provider)
    import app.tax_verification as tax
    monkeypatch.setattr(tax,'supplementary_business',lambda code:None)
    (tmp_path/'index.html').write_text('isolated mobile fixture',encoding='utf-8')
    config=GatewayConfig('https://fixture.ngrok-free.dev','','',tmp_path,'local-launcher-fixture-only-'*3,
        access_password='local-gateway-fixture-only-password',remember_sessions=True)
    def forward(request):
        response=backend.request(request.method,request.url.raw_path.decode(),headers=dict(request.headers),content=request.content)
        return httpx.Response(response.status_code,headers={k:v for k,v in response.headers.items()
            if k.lower() not in ('content-length','content-encoding')},stream=httpx.ByteStream(response.content))
    with TestClient(create_gateway(config,transport=httpx.MockTransport(forward)),base_url=config.public_url) as phone:
        assert phone.post('/__mobile/login',data={'password':config.access_password},headers={'origin':config.public_url},follow_redirects=False).status_code==303
        login=phone.post('/api/v1/auth/login',json={'email':'employee1@phase2.test','password':password},headers={'origin':config.public_url})
        assert login.status_code==200
        h={'authorization':'Bearer '+login.json()['access_token'],'origin':config.public_url}
        data,extension,mime=source(kind)
        uploaded=phone.post('/api/v1/invoices/upload',headers=h,files={'file':('isolated.'+extension,data,mime)})
        assert uploaded.status_code==201
        invoice=uploaded.json();ident=invoice['id']
        assert Decimal(str(invoice['total_amount']))==Decimal('200000') if kind in ('xml','uncertain','provider_error') else Decimal(str(invoice['total_amount']))==100000
        assert invoice['approval_status']=='draft'
        if kind in ('no_tax','bill_vn','uncertain'):assert queries==[]
        if kind in ('no_tax','bill_vn'):assert invoice['document_type']=='bill'
        if kind=='provider_error':assert invoice['ocr']['tax_verification']['status']=='unavailable'
        body={'seller_address':'Reviewed address','discount_amount':'0','confirm_extraction':True}
        if kind=='uncertain':body['seller_tax_code']='0123456789'
        corrected=backend.put(f'/api/v1/invoices/{ident}',headers=token(users,'employee1'),json=body)
        assert corrected.status_code==200
        reopened=phone.get(f'/api/v1/invoices/{ident}',headers=h).json()
        assert reopened['seller_address']=='Reviewed address' and Decimal(reopened['discount_amount'])==0
        assert reopened['extraction_review']['state']=='reviewed'
        assert reopened['exact_values']==corrected.json()['exact_values']
        assert backend.get(f'/api/v1/invoices/{ident}',headers=token(users,'employee2')).status_code==404
        submitted=phone.post(f'/api/v1/invoices/{ident}/submit',headers=h)
        assert submitted.status_code==200 and submitted.json()['approval_status']=='pending'
        assert phone.put(f'/api/v1/invoices/{ident}',headers=h,json={'seller_name':'Blocked edit'}).status_code==400
        for role in ('accountant','admin'):
            reviewed=backend.get(f'/api/v1/invoices/{ident}',headers=token(users,role))
            assert reviewed.status_code==200 and reviewed.json()['approval_status']=='pending'
