"""Local tax-identifier evidence shared by invoice upload and tax chat.

No registry, checksum guesses, digit substitutions or external calls. A format
match establishes an observed identifier, never a registered/legal taxpayer.
"""
import re
import unicodedata
from time import monotonic


def folded(value):
    text = unicodedata.normalize('NFD',str(value or '').casefold().replace('đ','d'))
    return ''.join(c for c in text if not unicodedata.combining(c))


PARTY = re.compile(r'\b(?P<seller>(?:don|dxm)\s*v[ij]\s*ban\s*hang|nguoi ban(?: hang)?|nha cung cap|supplier|seller(?: name)?)\b|'
                   r'\b(?P<buyer>don\s*v[ij]\s*mua\s*hang|ten don vi mua hang|nguoi mua(?: hang)?|buyer(?: name)?)\b')
_VI_TAX_LABEL = r'(?:m\s*[s5]\s*t|ma\s+s[o0]\s+thu[e3])'
_EN_TAX_LABEL = r'tax\s*(?:code|[il]\s*d)'
LABEL = re.compile(r'\b(?:(?P<prefix>seller|supplier|buyer)\s+)?'
    rf'(?:{_VI_TAX_LABEL}\b(?:[^\S\r\n]*\({_EN_TAX_LABEL}\))?|'
    rf'{_EN_TAX_LABEL}\b(?:[^\S\r\n]*\({_VI_TAX_LABEL}\))?)'
    r'(?:\s+(?P<suffix>nguoi ban|nguoi mua|seller|supplier|buyer))?\s*[:;：#]?\s*')
PERSONAL = re.compile(r'\b(?:ho kinh doanh|ca nhan|so dinh danh ca nhan|personal tax)\b')
STOP = re.compile(r'^(?:stt|ten hang|description|tong tien|subtotal|grand total|ghi chu|note|ky ten)\b')
_SOFTWARE_NOTICE = re.compile(
    r'\b(?:(?:phat hanh|khoi tao|tao|lap|in)\s+(?:boi|bang|tu|qua|tren)\s+(?:he thong\s+)?phan mem|'
    r'(?:nha cung cap|don vi cung cap)\s+(?:phan mem|dich vu hoa don dien tu)|'
    r'(?:issued|generated|created|printed)\s+(?:by|with|using|via)\s+(?:the\s+)?'
    r'(?:[a-z0-9-]+\s+){0,3}(?:software|invoicing platform)|'
    r'(?:invoice\s+)?software\s+(?:provider|vendor)|powered by)\b'
)
_ITEM_HEADER = re.compile(r'^(?:stt|(?:item\s+)?no\.?)\b.*\b(?:ten hang|description|item name|product)\b')


def normalize_identifier(literal, *, personal=False):
    text = str(literal or '').strip()
    if not re.fullmatch(r'[0-9]+(?:[\s.\-]+[0-9]+)*',text):
        return None
    digits = re.sub(r'[\s.\-]','',text)
    if len(digits) in (10,13) or personal and len(digits)==12:
        return digits
    return None


def _literal(tail):
    """Only the labelled value and an adjacent numeric continuation, not phones."""
    lines=tail.splitlines()
    if not lines:
        return ''
    value=lines[0].strip()
    match=re.match(r'[0-9OoIl][0-9OoIl .\-]*',value)
    if not match:
        return ''
    value=match[0].strip()
    count=len(re.sub(r'\D','',value))
    if len(lines)>1 and (count<10 or value.endswith('-')):
        continuation=lines[1].strip()
        if re.fullmatch(r'-?\d{1,9}',continuation):
            value += '\n'+continuation
    return value


def _scan(text, page=1, scope=None, source='text', boxes=None):
    from .invoice_financials import reference_line_indices
    originals=text.splitlines()
    ignored=reference_line_indices(originals)
    plain=folded('\n'.join('' if i in ignored or re.search(
        r'\b(?:mst cu|ma so thue cu|old tax (?:id|code))\b',folded(line)) else line
        for i,line in enumerate(originals)))
    lines=plain.splitlines()
    offsets=[]
    at=0
    for line in plain.splitlines(keepends=True):
        offsets.append(at)
        at+=len(line)
    candidates=[]
    # OCR of an explicitly tagged document retains the source tag and value;
    # it is not treated as a native XML file or an unlabelled digit string.
    for match in re.finditer(r'<(Seller|Buyer)TaxCode\s*>([^<>\n]+)</\1TaxCode\s*>',text,re.I):
        literal=match[2].strip();code=normalize_identifier(literal)
        candidates.append({'role':match[1].lower(),'value':code,'literal':literal,'page':page,
            'line':text[:match.start()].count('\n'),'kind':'organization' if code else None,
            'source':'ocr_tagged_text','label_observed':True})
    for match in LABEL.finditer(plain):
        if len(candidates)>=64:
            break
        line=sum(offset<=match.start() for offset in offsets)-1
        current = lines[line] if 0 <= line < len(lines) else ''
        before_label = current[:match.start()-offsets[line]]
        software = bool(_SOFTWARE_NOTICE.search(before_label) or (
            line > 0 and not before_label.strip()
            and _SOFTWARE_NOTICE.search(lines[line-1]) and not LABEL.search(lines[line-1])
        ))
        if not software and STOP.match(current.strip()):
            continue
        previous=lines[max(0,line-24):line+1]
        role=scope
        explicit=match['prefix'] or match['suffix']
        if software:
            role='software_provider'
        elif explicit:
            role='buyer' if explicit in ('buyer','nguoi mua') else 'seller'
        else:
            context_lines = previous[:-1]+[plain[offsets[line]:match.start()]] if offsets else previous
            blocked=False
            for before in reversed(context_lines):
                if _SOFTWARE_NOTICE.search(before):
                    blocked=True
                    role=None
                    break
                # A tax label containing "nguoi mua" is not a new party header.
                if LABEL.search(before):
                    continue
                if STOP.search(before.strip()):
                    blocked=True
                    role=None
                    break
                parties=list(PARTY.finditer(before))
                party_roles={party.lastgroup for party in parties}
                if len(party_roles)==1:
                    role=next(iter(party_roles))
                    break
                if len(party_roles)>1:
                    # Without coordinates, a generic code in two columns has no role.
                    break
            company_headers={p.strip() for p in previous if re.match(r'^(?:cong ty|company|ho kinh doanh)\b',p.strip())}
            if role is None and not blocked and len(company_headers)==1:
                if not any(re.search(r'\bbuyer\b|don vi mua|nguoi mua',p) for p in previous):
                    role='seller'
        # A prior seller+buyer heading and explicit buyer tax label on this row
        # delimit the leading generic seller cell (the Task 4.2 same-line case).
        tail=plain[match.end():]
        following=LABEL.search(tail.split('\n',1)[0])
        if not software and not explicit and following and following['prefix']=='buyer' and any(
                {party.lastgroup for party in PARTY.finditer(p)}=={'seller','buyer'} for p in previous):
            role='seller'
        personal_lines=previous[-8:]
        for at in range(len(previous)-1,-1,-1):
            anchors=list(PARTY.finditer(previous[at])) if not LABEL.search(previous[at]) else []
            if anchors:
                personal_lines=previous[at:] if len(anchors)==1 and anchors[0].lastgroup==role else []
                break
        personal=bool(PERSONAL.search('\n'.join(personal_lines)))
        literal=_literal(tail)
        code=normalize_identifier(literal,personal=personal)
        fragments=tail.splitlines()
        if (code and len(code)==10 and len(fragments)>1
                and re.fullmatch(r'\d{3}',fragments[1].strip())):
            # Could be a branch suffix, or a separate numeric field. Retain both
            # source fragments but do not silently pick the shorter identifier.
            literal=literal+'\n'+fragments[1].strip()
            code=None
        kind='personal_identifier' if code and len(code)==12 else 'organization' if code else None
        entry={'value':code,'literal':literal,'role':role,'kind':kind,'page':page,
               'line':line,'source':source,'label_observed':True}
        if boxes and 0<=line<len(boxes):
            entry['bbox']=boxes[line]
        candidates.append(entry)
    return candidates


def _word_regions(words):
    """Reuse current visual rows; split only an explicit side-by-side header."""
    from .extraction import _spatial_lines
    rows=_spatial_lines(words)
    divider=None
    for row in rows:
        if _ITEM_HEADER.search(folded(' '.join(str(w[4]) for w in row)).strip()):
            break  # Footer signatures cannot define header columns.
        found={}
        for i,w in enumerate(row):
            label=PARTY.match(folded(' '.join(str(v[4]) for v in row[i:i+5])))
            if label:
                found[label.lastgroup]=w[0]
        if set(found)=={'seller','buyer'} and found['buyer']>found['seller']:
            divider=found['buyer']-max(w[3]-w[1] for w in row)*.5
            break
    for role in ('seller','buyer') if divider is not None else (None,):
        text,boxes=[],[]
        for row in rows:
            cells=[w for w in row if divider is None or (((w[0]+w[2])/2<divider)==(role=='seller'))]
            if cells:
                text.append(' '.join(str(w[4]) for w in cells))
                boxes.append([min(w[0] for w in cells),min(w[1] for w in cells),
                              max(w[2] for w in cells),max(w[3] for w in cells)])
                if divider is not None:
                    if role=='seller': boxes[-1][2]=min(boxes[-1][2],divider)
                    else: boxes[-1][0]=max(boxes[-1][0],divider)
        yield '\n'.join(text),boxes,role,divider if role=='seller' else None


def tax_identity(raw, *, pages=None, structured=None, source_format=None, incomplete=False):
    """Five explicit states, with unresolved candidates retained for human review."""
    candidates=[]
    authoritative=source_format in ('xml','text') and not incomplete
    if structured is not None:
        for role in ('seller','buyer'):
            literal=structured.get(role+'_tax_code')
            if literal is not None:
                personal=bool(PERSONAL.search(folded(structured.get(role+'_name'))))
                code=normalize_identifier(literal,personal=personal)
                candidates.append({'role':role,'value':code,'literal':literal,'page':1,
                    'kind':'personal_identifier' if code and len(code)==12 else 'organization' if code else None,
                    'source':'xml_element','label_observed':True})
    else:
        for page in pages or [{'raw_text':raw,'page':1}]:
            number=page.get('page',1)
            words=page.get('words')
            if words is None and page.get('boxes'):
                words=[(*b['polygon'][0],*b['polygon'][2],b['text']) for b in page['boxes']]
            text_candidates=_scan(page.get('raw_text',''),number)
            spatial=[]
            if words:
                for text,boxes,role,_ in _word_regions(words):
                    spatial.extend(_scan(text,number,role,'coordinates',boxes))
            # Coordinate roles outrank flattened reading order only for codes
            # explicitly supported by those coordinate regions.
            spatial_values={c['value'] for c in spatial if c['value'] and c['role'] in ('seller','buyer')}
            page_candidates=[c for c in text_candidates if c['role']=='software_provider' or c['value'] not in spatial_values]
            page_candidates.extend(spatial)
            page_candidates.extend(page.get('tax_crop_candidates',[]))
            software_values={c['value'] for c in page_candidates if c['role']=='software_provider' and c['value']}
            candidates.extend(c for c in page_candidates
                              if c['role']=='software_provider' or c['value'] not in software_values)
        if pages and not incomplete:
            authoritative=all(p.get('source')=='pdf-text' and p.get('text_complete') for p in pages)
    result={'candidates':candidates[:128],'roles':{}}
    for role in ('seller','buyer'):
        selected=[c for c in candidates if c['role']==role]
        codes={c['value'] for c in selected if c['value']}
        valid=next(iter(codes)) if len(codes)==1 else None
        if len(codes)>1:
            state='uncertain'
        elif valid:
            state='extracted'
        elif selected:
            state='unreadable' if all(not c['literal'] for c in selected) else 'uncertain'
        elif candidates:
            state='insufficient_evidence' if any(c['role'] is None for c in candidates) else 'not_present' if authoritative else 'insufficient_evidence'
        else:
            state='not_present' if authoritative else 'insufficient_evidence'
        result['roles'][role]={'state':state,'value':valid,'kind':next((c['kind'] for c in selected if c['value']==valid),None),
            'lookup_eligible':bool(valid and len(valid) in (10,13)),
            'evidence':[c for c in selected if c['value']==valid] if valid else []}
    result['requires_review']=any(r['state'] in ('uncertain','unreadable') for r in result['roles'].values()) or any(c['role'] is None for c in candidates)
    result['state']=('extracted' if any(r['state']=='extracted' for r in result['roles'].values()) and not result['requires_review'] else
        'uncertain' if any(c['literal'] for c in candidates) else 'unreadable' if candidates else
        'not_present' if authoritative else 'insufficient_evidence')
    return result


def recover_tax_regions(image, words, *, page=1, budget=None):
    """At most two labelled crops/document, two agreeing OCR reads/crop, 3s/read."""
    import pytesseract
    from PIL import ImageOps
    budget=budget if budget is not None else {'remaining':2,'started':monotonic(),'attempts':0}
    output=[]
    for text,boxes,role,right_boundary in _word_regions(words):
        for candidate in _scan(text,page,role,'coordinates',boxes):
            if candidate['value'] or candidate['role']=='software_provider' or not candidate.get('bbox'):
                continue
            if budget['remaining']<=0 or monotonic()-budget['started']>10:
                return output
            budget['remaining']-=1
            x0,y0,x1,y1=candidate['bbox']
            h=max(10,y1-y0)
            # Keep the party-column boundary; never consume the other side.
            # The unread digits may extend beyond every recognized word box.
            # Extend to the column edge, not the last recognized glyph.
            right=right_boundary if right_boundary is not None else image.width
            crop=image.crop((max(0,x0-h),max(0,y0-h*.3),min(image.width,right),min(image.height,y1+h*3)))
            crop=ImageOps.autocontrast(crop.convert('L'))
            if crop.width*crop.height<2_000_000:
                crop=crop.resize((crop.width*2,crop.height*2))
            reads=[]
            try:
                for mode in (6,11):
                    budget['attempts']+=1
                    read=pytesseract.image_to_string(crop,lang='vie+eng',config=f'--psm {mode}',timeout=3)
                    parsed=_scan(read,page,candidate['role'],'tax_region_ocr')
                    values={c['value'] for c in parsed if c['value']}
                    primary=parsed[0] if parsed else None
                    # Never borrow a later buyer/other tax label when the target
                    # label remains empty, even when both OCR passes agree.
                    reads.append(primary['value'] if primary and primary['role']==candidate['role']
                                 and primary['value'] and values=={primary['value']} else None)
                if reads[0] and reads[0]==reads[1]:
                    output.append({**candidate,'value':reads[0],'literal':reads[0],
                        'kind':'organization' if len(reads[0]) in (10,13) else 'personal_identifier',
                        'source':'tax_region_ocr','ocr_agreement':2})
            except (RuntimeError,OSError,pytesseract.TesseractError):
                pass  # Local OCR remains usable even if this optional crop fails.
            finally:
                crop.close()
    return output
