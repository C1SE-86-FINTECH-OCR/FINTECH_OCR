from app import invoice_vision
from app.invoice_lookup import extract_lookup, lookup_url, public_lookup, supplement_pdf_lookup


def test_lookup_scans_last_pdf_page_and_preserves_competing_providers():
    pages = [
        {'page': 1, 'raw_text': 'Đơn vị bán hàng: Viettel\nMã cơ quan thuế: AUTH-123', 'source': 'pdf-text'},
        {'page': 2, 'raw_text': 'Tra cứu tại Website: www.meinvoice.vn/tra-cuu/\nMã tra cứu hóa đơn: XY_Z12',
         'source': 'pdf-text'},
    ]
    result = extract_lookup('', metadata={'evidence': {'pages': pages}},
                            qr_url='https://asiainvoice.vn/tra-cuu?untrusted=1')
    assert result['candidates']['lookup_code'] == [{'value': 'XY_Z12', 'page': 2, 'source': 'pdf-text'}]
    assert {item['provider_id'] for item in result['candidates']['verification_url']} == {'misa', 'asia'}
    assert {item['value'] for item in result['candidates']['provider_name']} == {'MISA meInvoice', 'ASIA Invoice'}
    assert result['candidates']['tax_authority_code'][0]['value'] == 'AUTH-123'


def test_lookup_ignores_redirect_parameters_credentials_and_lookalike_domains():
    assert lookup_url('https://asiainvoice.vn@bad.example.com/tra-cuu') is None
    assert lookup_url('https://asiainvoice.vn:444/tra-cuu') is None
    assert lookup_url('https://asiainvoice.vn.evil.com/tra-cuu')['open_url'] is None
    assert lookup_url('https://asiainvoice.vn/redirect?goto=evil.com')['open_url'] is None
    assert lookup_url('https://asiainvoice.vn/tra-cuu?goto=evil.com')['open_url'] == 'https://asiainvoice.vn/tra-cuu'
    config = extract_lookup('Tra cứu tại asiainvoice.vn.evil/tra-cuu')
    assert not any(entry['open_url'] for entry in config['candidates']['verification_url'])


def test_xml_fields_and_gemini_suggestions_keep_independent_provenance():
    metadata = extract_lookup('', xml_bytes=b'<HDon><DLHDon><KHMSHDon>1</KHMSHDon><MaTraCuu>XML-01</MaTraCuu>'
                              b'</DLHDon><MCCQT>AUTH-01</MCCQT></HDon>')
    assert metadata['candidates']['invoice_template'][0]['value'] == '1'
    result = invoice_vision._validate_review({'status': 'completed', 'proposal': {'cells': [
        {'field': 'lookup_code', 'state': 'observed', 'value': {'value': 'AI-01', 'evidence': 'Code AI-01'}},
        {'field': 'verification_url', 'state': 'observed',
         'value': {'value': 'https://evil.com/', 'evidence': 'https://evil.com/'}},
    ]}}, {'fields': {}, 'items': []})
    assert not result['proposal']['cells']
    view = public_lookup({'_ocr': {'invoice_lookup': metadata, 'vision_requests': {'attempts': {'x': result}}}})
    assert [entry['source'] for entry in view['candidates']['lookup_code']] == ['xml', 'gemini']
    assert view['candidates']['verification_url'] == []


def test_viettel_uses_new_portal_for_existing_ocr_evidence():
    url = 'https://vinvoice.viettel.vn/utilities/invoice-search'
    saved = extract_lookup('Website tra cứu: ' + url)
    entry = saved['candidates']['verification_url'][0]
    entry.update(open_url=None, provider_id=None)  # Metadata recorded before this host was allowed.
    view = public_lookup({'_ocr': {'invoice_lookup': saved}})
    assert entry['open_url'] is None
    assert view['candidates']['verification_url'][0]['open_url'] == url
    assert next(portal for portal in view['portals'] if portal['id'] == 'viettel')['url'] == url
    assert lookup_url(url + '?redirect=evil.com')['open_url'] == url
    assert lookup_url(url.replace('viettel.vn', 'viettel.vn.evil.com'))['open_url'] is None


def test_pdf_footer_fallback_keeps_lookup_when_main_ocr_stops_early():
    import fitz
    with fitz.open() as pdf:
        pdf.new_page()
        page = pdf.new_page()
        page.insert_text((35, page.rect.height - 40), 'Lookup code: LAST-01')
        data = pdf.tobytes()
    metadata = {'evidence': {'pages': [{'page': 1, 'status': 'completed', 'raw_text': 'Page one'}], 'truncated': True}}
    lookup = extract_lookup('', metadata={**metadata, 'lookup_pages': supplement_pdf_lookup(data, metadata)})
    assert lookup['coverage_incomplete']
    assert lookup['candidates']['lookup_code'][0] == {'value': 'LAST-01', 'source': 'pdf_footer', 'page': 2}
