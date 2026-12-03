from .system_health import observe, record
"""Business identity lookup; never certifies invoice authenticity."""
import re
import time
import unicodedata
from threading import Lock, RLock
from copy import deepcopy
from datetime import datetime, timezone
import httpx
import os
from pathlib import Path

_cache = {}
_lock = Lock()
_token = None
_lookup_lock = RLock()
_business_lock = RLock()
_business_cache = {}


def _fetch_supplementary_business(code):
    """Optional authorized Casso IDKit; never scrape tax portals or log credentials."""
    global _token
    app_id, secret = os.getenv('CASSO_APP_ID'), os.getenv('CASSO_APP_SECRET')
    if not app_id or not secret:
        from dotenv import dotenv_values
        config = dotenv_values(Path(__file__).resolve().parents[1]/'.env', interpolate=False)
        app_id, secret = app_id or config.get('CASSO_APP_ID'), secret or config.get('CASSO_APP_SECRET')
    if not app_id or not secret:
        return None
    try:
        with _lock:
            token = _token
        if not token or token[0] <= time.monotonic():
            response = httpx.post('https://openapi.casso.vn/oauth/token',
                                 json={'app_id':app_id,'app_secret':secret},timeout=8)
            response.raise_for_status()
            data = response.json()
            value = data.get('access_token')
            if not isinstance(value,str) or not value:
                return None
            token = (time.monotonic()+min(840,max(1,int(data.get('expires_in',900))-30)),value)
            with _lock:
                _token = token
        path_code = code[:10]+'-'+code[10:] if len(code)==13 else code
        response = httpx.get('https://openapi.casso.vn/idkit/v1/business/'+path_code,
                             headers={'Authorization':'Bearer '+token[1]},timeout=8)
        response.raise_for_status()
        data=response.json()
        business=data.get('business') or (data.get('data') or {}).get('business')
        if not isinstance(business,dict) or re.sub(r'[^0-9]','',str(business.get('taxCode',''))) != code:
            record('tax_casso', 'limited', 'not_confirmed')
            return None
        record('tax_casso', 'healthy', 'recent_operation_succeeded')
        return business
    except (httpx.HTTPError,ValueError,TypeError,AttributeError):
        record('tax_casso', 'error', 'recent_operation_failed')
        return None

def supplementary_business(code):
    if not re.fullmatch(r'[0-9]{10}(?:[0-9]{3})?',str(code or '')):
        return None
    if not _business_lock.acquire(timeout=.25):return None
    try:
        entry=_business_cache.get(code)
        if entry and entry[0]>time.monotonic():
            value=deepcopy(entry[1])
            if value:value['_lookup_cached']=True
            return value
        value=_fetch_supplementary_business(code)
        if value:value={**value,'_lookup_checked_at':datetime.now(timezone.utc).isoformat(),'_lookup_cached':False}
        if len(_business_cache)>=512:_business_cache.pop(next(iter(_business_cache)))
        _business_cache[code]=(time.monotonic()+(3600 if value else 30),deepcopy(value))
        return deepcopy(value)
    finally:
        _business_lock.release()


def normalize_name(value):
    text = unicodedata.normalize('NFD', str(value or '').casefold().replace('\u0111', 'd'))
    return ''.join(c for c in text if c.isalnum())


def name_tokens(value):
    text = unicodedata.normalize('NFD', str(value or '').casefold().replace('\u0111','d'))
    text = ''.join(c for c in text if not unicodedata.combining(c))
    for pattern, replacement in ((r'\bcty\b','cong ty'), (r'\btnhh\b','trach nhiem huu han'),
                                 (r'\b(?:ctcp|cp)\b','co phan'), (r'\btm\b','thuong mai'),
                                 (r'\bdv\b','dich vu'), (r'\bvn\b','viet nam')):
        text = re.sub(pattern,replacement,text)
    return re.findall(r'[a-z0-9]+',text)


def compare_names(observed, registered, *, complete=False):
    left,right = name_tokens(observed),name_tokens(registered)
    if not left or not right:
        return 'insufficient_data'
    if left == right:
        return 'match'
    # Preserve order; missing OCR words never prove a different legal identity.
    def subsequence(a,b):
        values=iter(b)
        return all(any(word==candidate for candidate in values) for word in a)
    if subsequence(left,right) or subsequence(right,left):
        return 'partial_match'
    return 'mismatch' if complete else 'insufficient_data'


def _address_tokens(value):
    text = unicodedata.normalize('NFC', str(value or '').casefold())
    text = text.translate(str.maketrans({'\u00ad': '', '‐': '-', '‑': '-', '–': '-', '—': '-'}))

    def expand_city(match):
        prefix = text[:match.start()].rstrip()
        if not prefix or prefix.endswith((',', ';')) or (
                re.search(r'\b(?:phường|xã|quận|huyện|thị trấn)\s+\S', prefix)
                and not re.search(r'\b(?:đường|phố|lô|số|phường|xã|quận|huyện)\s*$', prefix)):
            return 'thành phố'
        return match[0]

    text = re.sub(r'\b(?:t\s*\.\s*p\b|tp\b)\.?', expand_city, text)
    # A dash between words is punctuation. Keep separators inside numbered
    # addresses, including house numbers and ranges such as 12/3 and 12-14.
    text = re.sub(r'(?<=\d)\s*([/-])\s*(?=\d)', r'\1', text)
    text = re.sub(r'(?<!\d)-(?!\d)|(?<!\w)-|-(?!\w)', ' ', text)
    tokens = re.findall(r'[^\W_]+(?:[/-][^\W_]+)*', text)
    if tokens[-2:] == ['việt', 'nam']:
        del tokens[-2:]
    return tokens


def compare_addresses(observed, registered, *, complete=False):
    """Require complete matching components after conservative spelling normalization."""
    left, right = _address_tokens(observed), _address_tokens(registered)
    if not left or not right:
        return 'unconfirmed'
    if any(re.search(r'\?|\.{2,}|…|\b(?:không rõ|chưa rõ|n/a|unknown)\b', str(value), re.I)
           for value in (observed, registered)):
        return 'needs_review'

    def has_address_detail(tokens):
        text = ' '.join(tokens)
        number = r'[a-z]*\d[^\s]*'
        site_name = r'(?!đường\b|phố\b|phường\b|xã\b|quận\b|huyện\b|tỉnh\b|thành phố\b)[^\W\d_]'
        premise = (re.search(r'\blô ' + number + ' ' + site_name, text)
                   or re.match(r'^(?:số )?' + number + r' (?:đường |phố )?' + site_name, text))
        return bool(premise
                    and re.search(r'\b(?:phường|xã|thị trấn) (?!quận\b|huyện\b|tỉnh\b|thành phố\b)\w', text)
                    and re.search(r'\b(?:thành phố|tỉnh) [^\W\d_]', text))

    if not has_address_detail(left) or not has_address_detail(right):
        return 'needs_review'
    if left == right:
        return 'match'
    return 'mismatch' if complete else 'needs_review'


_ADDRESS_LABEL = re.compile(r'^(?:dia\s+ch[i1]|(?:registered\s+)?address)'
                            r'(?:\s*\((?:address|dia chi)\))?\s*(?:[:：]\s*(.*))?$')
_ADDRESS_BOUNDARY = re.compile(
    r'^(?:m\s*s\s*t|ma so thue|tax (?:code|id)|dien thoai|phone|tel|fax|email|website|'
    r'(?:so )?tai khoan|ngan hang|bank|payment|hinh thuc|ho ten|ten don vi|company name|'
    r'ngay|date|ky hieu|so hoa don|stt|ten hang|description|tong|subtotal|ghi chu|ky ten)\b'
)
_ADDRESS_CONTINUATION = re.compile(
    r'^(?:lo|cum|khu|thon|ap|to|duong|pho|phuong|xa|huyen|quan|thi xa|thanh pho|tinh|'
    r'p\.|q\.|tp\.|viet nam|vietnam|ward|district|province|city)(?:\s|,|$)'
)
_ADDRESS_PARTY = re.compile(r'^(?:(?P<seller>ben ban)\b|(?P<buyer>ben mua|khach hang|customer)\b)')
_ITEM_DESCRIPTION_HEADING = re.compile(r'\b(?:ten hang(?: hoa)?|description|item name)\b')
_ITEM_AMOUNT_HEADING = re.compile(r'\b(?:thanh tien|line total|amount)\b')


def _address_candidates(raw, *, visual_page=None):
    from .invoice_financials import current_document_text, party_section_role
    from .tax_identity import PARTY, STOP, folded

    candidates = {'seller': {}, 'buyer': {}}
    pages = enumerate(current_document_text(raw, preserve_line_gaps=True).split('\f'), 1)
    if visual_page is not None:
        page, lines, starts, from_source = visual_page
        pages = [(page, '\n'.join(lines))]
    for page, text in pages:
        lines = [line.strip() for line in text.splitlines()]
        plain_lines = [' '.join(folded(line).split()) for line in lines]
        role = None
        role_start = None
        for index, plain in enumerate(plain_lines):
            # A visual row containing both table columns marks the end of
            # the party block. Signature labels below it cannot veto the block.
            if (visual_page is not None and _ITEM_DESCRIPTION_HEADING.search(plain)
                    and _ITEM_AMOUNT_HEADING.search(plain)):
                break
            labels = list(PARTY.finditer(plain))
            alias = _ADDRESS_PARTY.match(plain)
            if alias:
                labels.insert(0, alias)
            section = party_section_role(plain)
            if labels or section:
                roles = {label.lastgroup for label in labels}
                heading = labels and (labels[0].start() == 0 or (
                    visual_page is not None and labels[0].lastgroup == 'buyer'
                    and re.fullmatch(r'ho va ten\s+', plain[:labels[0].start()])))
                if visual_page is not None and len(roles) > 1:
                    return {'seller': {}, 'buyer': {}}
                role = (section or
                        (labels[0].lastgroup if len(roles) == 1 and heading else None))
                role_start = starts[index] if visual_page is not None else None
                continue
            if STOP.search(plain) or re.match(r'^(?:cong tien|grand total|so tien bang chu)\b', plain):
                role = None
            match = _ADDRESS_LABEL.fullmatch(plain)
            if not role or not match:
                continue
            if visual_page is not None and (not from_source[index] or starts[index] is None or role_start is None
                                            or abs(starts[index] - role_start) > 12):
                continue
            value = re.split(r'[:：]', lines[index], maxsplit=1)[-1].strip() if match[1] else ''
            if re.search(r'[:：]', value):
                continue
            parts = [value] if value else []
            end = index
            for offset in range(index + 1, min(len(lines), index + 5)):
                continuation = plain_lines[offset]
                if (not continuation or PARTY.search(continuation) or party_section_role(continuation)
                        or _ADDRESS_BOUNDARY.search(continuation) or re.search(r'[:：]', continuation)):
                    break
                if visual_page is not None and (not from_source[offset] or starts[offset] is None
                                                or abs(starts[offset] - starts[index]) > 12):
                    break
                if not (_ADDRESS_CONTINUATION.match(continuation)
                        or (parts and parts[-1].endswith((',', '-')) and re.search(r'[a-z]', continuation))
                        or (not parts and re.match(r'^(?:so\s+)?\d+\s+\S', continuation))):
                    break
                parts.append(lines[offset])
                end = offset
            literal = ' '.join(parts)
            if literal and len(literal) <= 1000:
                candidates[role][literal] = {'value': literal, 'page': page, 'lines': lines[index:end + 1]}
    return candidates


def document_addresses(raw, *, pdf_pages=()):
    """Use page coordinates only when text alone cannot assign the address."""
    from .extraction import _spatial_lines
    from .invoice_financials import current_document_text
    from .tax_identity import folded
    from statistics import median

    candidates = _address_candidates(raw)
    if all(candidates.values()):
        return {role + '_address': next(iter(values.values())) for role, values in candidates.items() if len(values) == 1}

    def key(text):
        return ''.join(folded(text).split())

    spatial = {'seller': {}, 'buyer': {}}
    for page in pdf_pages:
        if page.get('source') != 'pdf-text' or page.get('status') != 'completed' or not page.get('boxes'):
            continue
        originals = {}
        for line in current_document_text(page.get('raw_text', '')).splitlines():
            originals.setdefault(key(line), set()).add(line)
        words = [(*box['polygon'][0], *box['polygon'][2], box['text']) for box in page['boxes']]
        lines, starts, from_source = [], [], []
        for row in _spatial_lines(words):
            text = ' '.join(word[4] for word in row)
            matches = originals.get(key(text), set())
            # Never combine two distant cells into one address line.
            gap_limit = 3 * median(word[3] - word[1] for word in row)
            separate = any(right[0] - left[2] > gap_limit for left, right in zip(row, row[1:]))
            lines.append(next(iter(matches)) if len(matches) == 1 else text)
            starts.append(None if separate else row[0][0])
            from_source.append(len(matches) == 1)
        for role, found in _address_candidates('', visual_page=(page['page'], lines, starts, from_source)).items():
            for value, observation in found.items():
                observation['source'] = 'pdf-layout'
                observation['value'] = ' '.join(value.split())
                spatial[role][key(value)] = observation

    result = {}
    for role, values in candidates.items():
        if len(values) == 1:
            result[role + '_address'] = next(iter(values.values()))
        elif not values and len(spatial[role]) == 1:
            other = 'buyer' if role == 'seller' else 'seller'
            literal, observation = next(iter(spatial[role].items()))
            if literal not in spatial[other] and all(literal != key(value) for value in candidates[other]):
                result[role + '_address'] = observation
    return result


def document_identity(raw, fields, source_format=None, *, tax_evidence=None, pdf_pages=()):
    """Recover only contiguous source lines, never complete a name from registry data."""
    result=dict(fields)
    from .tax_identity import tax_identity
    identity = tax_evidence if tax_evidence is not None else tax_identity(raw,
        structured=fields if source_format=='xml' else None,source_format=source_format)
    for role,observation in identity['roles'].items():
        result[role+'_tax_code'] = observation['value']
    result['tax_identity'] = identity
    folded=' '.join(name_tokens(raw))
    kind = ('tax_registration' if 'giay chung nhan dang ky thue' in folded else
            'business_registration' if 'giay chung nhan dang ky doanh nghiep' in folded else
            'invoice' if re.search(r'\b(?:hoa don|invoice)\b',folded) or (source_format=='xml' and fields.get('document_type')=='einvoice') else 'other')
    result['tax_document_kind']=kind
    result['seller_name_complete'] = source_format == 'xml' and bool(fields.get('seller_name'))
    lines=[line.strip() for line in raw.replace('\f','\n\n').splitlines()]
    addresses = document_addresses(raw, pdf_pages=pdf_pages if source_format == 'pdf' else ())
    result['document_addresses'] = addresses
    result.update({key: observation['value'] for key, observation in addresses.items()})
    if 'seller_address' in addresses:
        result['seller_address_complete']=source_format=='xml'
    original=str(fields.get('seller_name') or '').strip()
    from .invoice_financials import party_value_kind
    def allowed_name(value):
        folded=' '.join(name_tokens(value))
        return (bool(value) and party_value_kind(value) in (None,'name_candidate')
                and not re.search(r'^(?:giay chung nhan|dang ky thue|dang ky doanh nghiep|hoa don|tong hop thanh toan|cong hoa|doc lap tu do)\b',folded))
    if original and not allowed_name(original):
        result['rejected_name_observation']=original
        result['seller_name']=None
        original=''
    # A labeled taxpayer/seller field takes precedence over an OCR title.
    for index,line in enumerate(lines):
        match=re.match(r'^\s*(?:\d+[.)]\s*)?(?:tên người nộp thuế|tên doanh nghiệp|tên công ty|đơn vị bán hàng|người bán|seller|supplier)\s*[:：]\s*(.*)$',line,re.I)
        if match:
            candidate=match.group(1).strip() or (lines[index+1] if index+1<len(lines) else '')
            if allowed_name(candidate):
                original=candidate
                result['seller_name']=candidate
                break
    if not original and kind in ('tax_registration','business_registration'):
        candidates=[line for line in lines if re.match(r'^(?:cong ty|cty|company)\b',' '.join(name_tokens(line))) and allowed_name(line)]
        if len({tuple(name_tokens(value)) for value in candidates})==1:
            original=candidates[0]
            result['seller_name']=original
    for index,line in enumerate(lines):
        literal=re.sub(r'^(?:tên người nộp thuế|tên doanh nghiệp|tên công ty|đơn vị bán hàng|người bán|seller|supplier)\s*[:：]\s*','',line,flags=re.I)
        candidate, previous = name_tokens(literal), name_tokens(original)
        if previous and candidate[:len(previous)] == previous and (candidate==previous or candidate[:2]==['cong','ty']):
            parts=[literal]
            for continuation in lines[index+1:index+3]:
                if (not allowed_name(continuation) or ':' in continuation or re.search(r'\d',continuation)
                        or not continuation.isupper()
                        or re.match(r'^(?:cong ty|cty|company|corporation|cuc thue|tong cuc|so ke hoach)\b',' '.join(name_tokens(continuation)))
                        or re.search(r'\b(?:mst|ma so|dia chi|nguoi mua|buyer|ngan hang|tax|address|ky ten|hoa don|giay chung nhan|cong hoa|doc lap|ten nguoi)\b',' '.join(name_tokens(continuation)))):
                    break
                parts.append(continuation)
            result['seller_name']=' '.join(parts)
            result['seller_name_source_lines']=parts
            break
    return result

@observe('tax_vietqr')
def _verify_tax_code(tax_code, expected_name=None, expected_address=None, refresh=False):
    from .tax_identity import normalize_identifier
    code = normalize_identifier(tax_code) or str(tax_code or '').strip()
    base = {'tax_code': code, 'source': 'VietQR business API',
            'invoice_authenticity_verified': False}
    if not re.fullmatch(r"[0-9]{10}(?:[0-9]{3})?", code):
        return {**base, 'status': 'invalid_or_missing_tax_code'}
    key = code
    with _lock:
        entry = _cache.get(key)
    if entry and entry[0] > time.monotonic() and (not refresh or time.monotonic() - entry[2] < 10):
        result = dict(entry[1], cached=True)
    else:
        try:
            path_code = code[:10]+'-'+code[10:] if len(code)==13 else code
            response = httpx.get('https://api.vietqr.io/v2/business/' + path_code,
                                 timeout=httpx.Timeout(10, connect=5), follow_redirects=False)
            response.raise_for_status()
            payload = response.json()
            data = payload.get('data')
            if payload.get('code') == '52':
                result = {**base, 'status': 'not_found'}
            elif payload.get('code') == '51':
                result = {**base, 'status': 'invalid_or_missing_tax_code'}
            elif payload.get('code') == '00' and isinstance(data, dict) and re.sub(r'[^0-9]', '', str(data.get('id', ''))) == code and isinstance(data.get('name'), str) and data['name'].strip():
                result = {**base, 'status': 'found', 'registered_name': data['name'],
                          'registered_address': data.get('address') if isinstance(data.get('address'),str) else None}
            else:
                result = {**base, 'status': 'unavailable', 'reason': 'invalid_provider_response'}
            result.update(checked_at=datetime.now(timezone.utc).isoformat(), cached=False)
            with _lock:
                if len(_cache) >= 512:
                    _cache.pop(next(iter(_cache)))
                _cache[key] = (time.monotonic() + (3600 if result['status'] == 'found' else 30 if result['status']=='unavailable' else 60), dict(result), time.monotonic())
        except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
            failure = {**base, 'status': 'unavailable', 'error_type': type(exc).__name__,
                       'checked_at': datetime.now(timezone.utc).isoformat(),
                       'http_status': getattr(getattr(exc, 'response', None), 'status_code', None)}
            with _lock:
                if len(_cache) >= 512:
                    _cache.pop(next(iter(_cache)))
                _cache[key] = (time.monotonic()+30, dict(failure), time.monotonic())
            return failure
    if result['status'] == 'found':
        result['name_comparison'] = compare_names(expected_name,result['registered_name'])
    return result


def verify_tax_code(tax_code, expected_name=None, expected_address=None, refresh=False):
    # Serialize cache fill, including concurrent uploads of the same company.
    if not _lookup_lock.acquire(timeout=.25):
        return {'tax_code':str(tax_code or ''),'status':'unavailable','reason':'lookup_busy',
                'source':'VietQR business API','invoice_authenticity_verified':False}
    try:
        return _verify_tax_code(tax_code,expected_name,expected_address,refresh)
    finally:
        _lookup_lock.release()


def verify_observed_tax(fields, identity=None, *, refresh=False, lookup=None):
    """Only confirmed organization identifiers may reach existing providers."""
    observation=(identity or {}).get('roles',{}).get('seller')
    if observation is not None and (observation.get('state')!='extracted' or not observation.get('lookup_eligible')
            or observation.get('value') != fields.get('seller_tax_code')):
        return {'tax_code':'','status':'invalid_or_missing_tax_code','source':'Local document evidence',
                'invoice_authenticity_verified':False,
                'reason':'personal_identifier_requires_authorized_lookup' if observation.get('kind')=='personal_identifier' else 'tax_identity_not_confirmed',
                'tax_id_observation':{'state':observation['state'],'kind':observation.get('kind'),
                                      'lookup_eligible':False}}
    result=(lookup or verify_tax_code)(fields.get('seller_tax_code'),fields.get('seller_name'),refresh=refresh)
    if observation is not None:
        result={**result,'tax_id_observation':{'state':observation['state'],'kind':observation.get('kind'),
                                            'lookup_eligible':observation['lookup_eligible']}}
    return result


def _verification_context(fields, refresh=False, *, lookup=None):
    try:
        result = verify_observed_tax(fields, fields.get('tax_identity'), refresh=refresh,lookup=lookup)
    except Exception as exc:
        result={'tax_code':'','status':'unavailable','source':'Tax lookup',
                'error_type':type(exc).__name__,'invoice_authenticity_verified':False}
    result.setdefault('checked_at',datetime.now(timezone.utc).isoformat())
    result['official_lookup_url'] = 'https://hoadondientu.gdt.gov.vn/'
    result['invoice_verification_status'] = 'not_verified'
    result['document_kind'] = fields.get('tax_document_kind','unknown')
    if result['document_kind'] in ('tax_registration','business_registration','other'):
        result['invoice_verification_status']='not_applicable'
    result['name_observation_complete'] = fields.get('seller_name_complete') is True
    if result['status']=='found':
        result['name_comparison']=compare_names(fields.get('seller_name'),result['registered_name'],complete=result['name_observation_complete'])
    result['operating_status'] = None
    result['tax_department'] = None
    try:
        extra = supplementary_business(result['tax_code']) if result['status'] == 'found' else None
    except Exception:
        extra = None
    result['sources']=[{'source':result.get('source'),'status':result['status'],
        'checked_at':result['checked_at'],'name':result.get('registered_name'),'address':result.get('registered_address')}]
    conflicts=[]
    if extra and re.sub(r'[^0-9]','',str(extra.get('taxCode',''))) != result.get('tax_code'):
        conflicts.append('tax_code')
        result['sources'].append({'source':'Casso IDKit','status':'unconfirmed','reason':'provider_identifier_mismatch'})
        extra=None
    if extra:
        result['sources'].append({'source':'Casso IDKit','status':'found',
            'checked_at':extra.get('_lookup_checked_at',datetime.now(timezone.utc).isoformat()),'cached':extra.get('_lookup_cached',False),
            'name':extra.get('name'),'address':extra.get('address')})
        for target,key in (('registered_name','name'),('registered_address','address')):
            value=extra.get(key)
            if isinstance(value,str) and value.strip() and result.get(target):
                agrees=(compare_names(result[target],value,complete=True)=='match' if key=='name'
                        else _address_tokens(result[target]) == _address_tokens(value))
                if not agrees:conflicts.append(target)
            elif isinstance(value,str) and value.strip():
                result[target]=value
        for target, key in (('operating_status','status'),('tax_department','taxDepartment')):
            value = extra.get(key)
            if isinstance(value, dict):
                value = value.get('name') or value.get('label')
            result[target] = value if isinstance(value,str) else None
        result['supplementary_source'] = 'Casso IDKit'
    result['supplementary_status']='available' if extra else 'unavailable' if result['status']=='found' else 'not_requested'
    result['comparisons'] = [
        {'field': 'tax_code', 'observed': fields.get('seller_tax_code'),
         'registered': result.get('tax_code') if result['status'] == 'found' else None,
         'status': 'match' if result['status'] == 'found' else 'unconfirmed'},
        {'field': 'name', 'observed': fields.get('seller_name'),
         'registered': result.get('registered_name'), 'status': result.get('name_comparison', 'unconfirmed')},
        {'field': 'address', 'observed': fields.get('seller_address'),
         'registered': result.get('registered_address'), 'status': compare_addresses(
             fields.get('seller_address'), result.get('registered_address'),
             complete=bool(fields.get('seller_address_complete')))},
    ]
    for key in ('operating_status','tax_department'):
        observed=fields.get(key)
        result['comparisons'].append({'field':key, 'observed':fields.get(key),
            'registered':result.get(key), 'status':('unconfirmed' if not observed or not result.get(key) else
                'match' if normalize_name(observed)==normalize_name(result[key]) else 'mismatch')})
    states=[row['status'] for row in result['comparisons'] if row['field'] in ('tax_code','name','address')
            or row['field']=='operating_status' and row['observed']]
    result['source_conflicts']=conflicts
    result['overall_comparison'] = ('mismatch' if 'mismatch' in states else
        'partial_match' if 'partial_match' in states else
        'match' if states and all(state=='match' for state in states) else
        'insufficient_data')
    if conflicts:result['overall_comparison']='insufficient_data'
    result['comparison_note'] = {
        'match':'Các trường có dữ liệu đối chiếu trùng khớp; không phải xác nhận hóa đơn hợp pháp.',
        'partial_match':'Tên có phần trùng khớp nhưng OCR có thể chưa đầy đủ; cần đối chiếu chứng từ.',
        'mismatch':'Có trường khác dữ liệu đăng ký; chưa kết luận gian lận hoặc tính hợp pháp.',
        'insufficient_data':'Đã giữ các kết quả từng trường; chưa đủ dữ liệu để kết luận tổng thể.'}[result['overall_comparison']]
    if conflicts:result['comparison_note']='Các nguồn cung cấp thông tin mâu thuẫn; giữ riêng kết quả từng nguồn và cần kiểm tra thủ công.'
    return result


def verification_context(fields, refresh=False, *, lookup=None):
    try:
        return _verification_context(fields,refresh,lookup=lookup)
    except Exception as exc:
        return {'tax_code':'','status':'unavailable','source':'Tax lookup','error_type':type(exc).__name__,
            'checked_at':datetime.now(timezone.utc).isoformat(),'comparisons':[],
            'overall_comparison':'insufficient_data','comparison_status':'insufficient_data',
            'comparison_note':'Tra cứu tạm thời không khả dụng; giữ nguyên dữ liệu chứng từ.',
            'invoice_authenticity_verified':False,'invoice_verification_status':'not_verified',
            'document_kind':fields.get('tax_document_kind','unknown'),
            'official_lookup_url':'https://hoadondientu.gdt.gov.vn/'}


def tax_question_code(question):
    if not re.search(r'\b(?:mst|tax|ma so thue)\b', unicodedata.normalize('NFD', question.casefold()).encode('ascii','ignore').decode()):
        return None
    match = re.search(r'(?<![0-9])([0-9]{10}(?:-?[0-9]{3})?)(?![0-9])', question)
    return match.group(1) if match else None


def tax_summary(result):
    if result['status'] == 'found':
        return ('Đã tìm thấy thông tin doanh nghiệp: ' + result.get('registered_name', '')
                + '. Kết quả chỉ đối chiếu thông tin đăng ký doanh nghiệp. '
                + ('Tình trạng hoạt động: '+result['operating_status']+'. ' if result.get('operating_status') else 'Chưa có dữ liệu tình trạng hoạt động. ')
                + ('Cơ quan thuế: '+result['tax_department']+'.' if result.get('tax_department') else 'Chưa có dữ liệu cơ quan thuế quản lý.'))
    return {'not_found': 'Nguồn tra cứu không tìm thấy mã số thuế; chưa thể kết luận doanh nghiệp không tồn tại.',
            'invalid_or_missing_tax_code': 'Chưa đọc được mã số thuế người bán hợp lệ; không tự suy đoán.',
            'unavailable': 'Nguồn tra cứu thuế tạm thời không khả dụng; dữ liệu OCR được giữ nguyên.'}.get(result['status'], 'Chưa xác minh.')
