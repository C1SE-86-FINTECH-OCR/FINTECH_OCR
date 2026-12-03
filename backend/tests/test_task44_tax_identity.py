"""Smart MST regressions. Synthetic values are never sent to live providers."""
import io
from decimal import Decimal
from types import SimpleNamespace

import pytest
from PIL import Image,ImageDraw,ImageFont,ImageFilter

from app.tax_identity import tax_identity,normalize_identifier,recover_tax_regions
from app.tax_verification import document_identity,verify_observed_tax
from app import extraction
from app.ocr_runtime import extract_document
from tests.test_task42_regressions import no_network,xml
from tests.test_mobile_upload import api_env


@pytest.mark.parametrize('label',['MST','M S T','M5T','Mã số thuế','Ma s0 thue','Tax Code','Tax ID','Tax lD',
                                  'MST (Tax Code)', 'Tax ID (Mã số thuế)'])
def test_label_variants_preserve_leading_zero(label):
    report=tax_identity(f'Supplier: SYNTHETIC ALPHA\n{label}: 0123456789',source_format='text')
    assert report['roles']['seller']['value']=='0123456789'
    assert report['roles']['buyer']['value'] is None


def test_software_provider_notice_and_unassigned_mst_never_supply_buyer():
    report = tax_identity('MST (Tax Code): 0123456789\n'
                          'Generated using invoicing software Example\nTax Code: 0987654321')
    assert report['requires_review']
    assert all(role['value'] is None for role in report['roles'].values())
    assert {(candidate['value'], candidate['role']) for candidate in report['candidates']} == {
        ('0123456789', None), ('0987654321', 'software_provider'),
    }


@pytest.mark.parametrize('literal,expected',[
    ('0123456789-001','0123456789001'),('0123456789 - 001','0123456789001'),
    ('0123456789-\n001','0123456789001'),('012345\n6789','0123456789'),
    ('0 1 2 3 4 5 6 7 8 9','0123456789')])
def test_fragmented_identifier(literal,expected):
    result=tax_identity('Supplier: ALPHA\nTax ID:\n'+literal)
    assert result['roles']['seller']['value']==expected


@pytest.mark.parametrize('text',[
    'Phone: 0123456789','Bank account: 0123456789001','Invoice no: 0123456789',
    'Order ID: 0123456789','Lookup code: 0123456789','CCCD: 012345678901'])
def test_unrelated_numbers_are_not_tax_identifiers(text):
    report=tax_identity('Supplier: ALPHA\n'+text)
    assert all(row['value'] is None for row in report['roles'].values())
    assert not report['candidates']


def test_same_line_and_multiple_tax_roles():
    report=tax_identity('Supplier: ALPHA   Buyer: BETA\nTax code: 0123456789   Buyer tax code: 0987654321')
    assert report['roles']['seller']['value']=='0123456789'
    assert report['roles']['buyer']['value']=='0987654321'


def test_conflicting_and_unassigned_candidates_are_not_auto_selected():
    conflict=tax_identity('Supplier: ALPHA\nMST: 0123456789\nTax ID: 0987654321')
    assert conflict['roles']['seller']['state']=='uncertain'
    assert conflict['roles']['seller']['value'] is None
    unassigned=tax_identity('MST: 0123456789')
    assert unassigned['requires_review'] and unassigned['candidates'][0]['value']=='0123456789'
    assert unassigned['roles']['seller']['value'] is None
    assert unassigned['roles']['buyer']['value'] is None
    fragment=tax_identity('Supplier: ALPHA\nMST: 0123456789\n001')
    assert fragment['roles']['seller']['value'] is None
    assert fragment['roles']['seller']['state']=='uncertain'
    companies=tax_identity('Company ALPHA\nCompany BETA\nTax ID: 0123456789')
    assert companies['roles']['seller']['value'] is None


def test_absent_unreadable_and_unverified_are_distinct():
    assert tax_identity('RECEIPT\nTotal: 0',source_format='text')['state']=='not_present'
    assert tax_identity('RECEIPT\nTotal: 0',source_format='png')['state']=='insufficient_evidence'
    report=tax_identity('Supplier: ALPHA\nMST:')
    assert report['roles']['seller']['state']=='unreadable'
    assert tax_identity('Supplier: ALPHA\nMST: 01234O6789')['roles']['seller']['state']=='uncertain'
    assert normalize_identifier('01234O6789') is None


def test_personal_identifier_needs_tax_context_and_never_queries_business_api():
    personal=tax_identity('Supplier: Hộ kinh doanh ALPHA\nMST: 012345678901')
    observed=personal['roles']['seller']
    assert observed['value']=='012345678901' and observed['kind']=='personal_identifier'
    assert not observed['lookup_eligible']
    fields={'seller_tax_code':observed['value'],'seller_name':'Hộ kinh doanh ALPHA'}
    result=verify_observed_tax(fields,personal,lookup=lambda *a,**k:pytest.fail('Personal data must stay local'))
    assert result['reason']=='personal_identifier_requires_authorized_lookup'
    assert result['tax_code']==''
    generic=tax_identity('Supplier: Company ALPHA\nMST: 012345678901')
    assert generic['roles']['seller']['value'] is None
    invoice=SimpleNamespace(**fields,document_type='bill',buyer_tax_code=None,invoice_number=None,
        invoice_date=None,total_amount=0,subtotal=None,vat_amount=None,vat_rate=None)
    assert dict((code,ok) for code,ok,_ in extraction.validate(invoice,[],tax_context=personal))['TAX-CODE']
    assert not dict((code,ok) for code,ok,_ in extraction.validate(invoice,[]))['TAX-CODE']


def test_personal_context_does_not_leak_between_parties():
    report=tax_identity('Supplier: Hộ kinh doanh ALPHA\nMST: 012345678901\n'
                        'Buyer: Company BETA\nMST: 098765432101')
    assert report['roles']['seller']['kind']=='personal_identifier'
    assert report['roles']['buyer']['value'] is None


def test_old_identifier_and_note_are_not_current_party_identifiers():
    report=tax_identity('Supplier: ALPHA\nTax ID: 0123456789\nOld tax ID: 0987654321\n'
                        'Note: Tax ID: 1111111111')
    assert report['roles']['seller']['value']=='0123456789'
    assert all(c['value']!='0987654321' for c in report['candidates'])


def test_coordinate_regions_disambiguate_identical_generic_labels():
    def w(x,y,text,width=80):return (x,y,x+width,y+14,text)
    words=[w(10,10,'Supplier:'),w(100,10,'ALPHA'),w(330,10,'Buyer:'),w(420,10,'BETA'),
           w(10,40,'Tax ID:'),w(100,40,'0123456789',100),w(330,40,'MST:'),w(420,40,'0987654321',100)]
    report=tax_identity('',pages=[{'page':2,'words':words,'raw_text':''}])
    assert report['roles']['seller']['value']=='0123456789'
    assert report['roles']['buyer']['value']=='0987654321'
    assert report['roles']['seller']['evidence'][0]['page']==2


def test_crop_requires_two_agreeing_reads_and_document_budget(monkeypatch):
    import pytesseract
    words=[(10,10,100,25,'Supplier:'),(110,10,170,25,'ALPHA'),(10,40,50,55,'MST:')]
    image=Image.new('RGB',(500,150),'white')
    calls=[]
    def read(*args,**kwargs):
        calls.append(kwargs)
        return 'MST: 0123456789'
    monkeypatch.setattr(pytesseract,'image_to_string',read)
    result=recover_tax_regions(image,words)
    assert len(calls)==2 and len(result)==1 and result[0]['ocr_agreement']==2
    values=iter(['MST: 0123456789','MST: 0987654321'])
    monkeypatch.setattr(pytesseract,'image_to_string',lambda *a,**k:next(values))
    assert recover_tax_regions(image,words)==[]
    assert recover_tax_regions(image,words,budget={'remaining':0,'started':0,'attempts':0})==[]
    monkeypatch.setattr(pytesseract,'image_to_string',
        lambda *a,**k:'MST:\nBuyer: BETA\nMST: 0987654321')
    assert recover_tax_regions(image,words)==[]  # No borrowing the buyer's code.


def test_real_crop_reads_digits_beyond_last_recognized_word():
    image=Image.new('RGB',(1000,220),'white')
    draw=ImageDraw.Draw(image)
    font=ImageFont.load_default(size=36)
    draw.text((20,20),'Supplier: ALPHA',font=font,fill='black')
    draw.text((20,90),'Tax ID: 0123456789',font=font,fill='black')
    # Initial OCR found only the label. Recovery must include unread right area.
    words=[(20,20,150,55,'Supplier:'),(160,20,280,55,'ALPHA'),(20,90,120,125,'Tax ID:')]
    recovered=recover_tax_regions(image,words)
    assert len(recovered)==1 and recovered[0]['value']=='0123456789'
    assert recovered[0]['source']=='tax_region_ocr' and recovered[0]['ocr_agreement']==2


def test_upload_chat_share_the_same_identifier_evidence():
    result=extract_document(xml(),'xml',allow_llm=False)
    fields=document_identity(result.raw_text,result.fields,'xml',tax_evidence=result.metadata['tax_identity'])
    for role in ('seller','buyer'):
        assert fields[role+'_tax_code']==result.fields[role+'_tax_code']
    assert fields['tax_identity']==result.metadata['tax_identity']


def test_upload_uncertain_tax_is_saved_without_provider_call(api_env,monkeypatch):
    from app import main
    from app.core import make_token
    client,users,_=api_env
    monkeypatch.setattr(main.settings,'ocr_pipeline','current')
    monkeypatch.setattr(main.settings,'ocr_invoice_gemini_enabled',False)
    monkeypatch.setattr(main,'verify_tax_code',lambda *a,**k:pytest.fail('Uncertain ID must not leave machine'))
    data=xml().replace(b'<MST>1234567890</MST>',b'<MST>12345O7890</MST>')
    headers={'Authorization':'Bearer '+make_token(users['employee1@phase2.test'],'employee')}
    result=client.post('/api/v1/invoices/upload',headers=headers,
        files={'file':('synthetic.xml',data,'application/xml')})
    assert result.status_code==201
    payload=result.json()
    assert Decimal(str(payload['total_amount']))==200000
    assert payload['seller_tax_code'] is None and payload['buyer_tax_code']=='0987654321'
    assert payload['ocr']['tax_identity']['roles']['seller']['state']=='uncertain'
    assert payload['ocr']['tax_verification']['reason']=='tax_identity_not_confirmed'
    # Candidate evidence is retained privately, not exposed by list/detail APIs.
    assert 'candidates' not in payload['ocr']['tax_identity']


@pytest.mark.parametrize('angle,blur',[(2,0),(0,.5)])
def test_real_tesseract_on_synthetic_rotated_and_blurred_tax_area(angle,blur):
    image=Image.new('RGB',(1300,600),'white')
    draw=ImageDraw.Draw(image)
    font=ImageFont.load_default(size=34)
    for i,line in enumerate(['VAT INVOICE','Supplier: ALPHA COMPANY','Tax ID: 0123456789',
                             'Buyer: BETA COMPANY','MST: 0987654321','Total: 100000']):
        draw.text((60,40+80*i),line,font=font,fill='black')
    if angle:image=image.rotate(angle,expand=True,fillcolor='white')
    if blur:image=image.filter(ImageFilter.GaussianBlur(blur))
    data=io.BytesIO();image.save(data,format='PNG')
    result=extract_document(data.getvalue(),'png',allow_llm=False)
    assert result.fields['seller_tax_code']=='0123456789'
    assert result.fields['buyer_tax_code']=='0987654321'
