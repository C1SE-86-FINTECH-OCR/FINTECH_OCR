"""Evidence-backed invoice lookup. This module never contacts printed URLs."""
import re
from unicodedata import normalize
from urllib.parse import urlsplit

from .extraction import _parse_xml, _plain, _xml_local_tag


PORTALS = {
    'tax': ('Cơ quan Thuế', 'https://hoadondientu.gdt.gov.vn/', {'hoadondientu.gdt.gov.vn'}),
    'viettel': ('Viettel S-Invoice', 'https://vinvoice.viettel.vn/utilities/invoice-search', {'vinvoice.viettel.vn'}),
    'vnpt': ('VNPT Invoice', 'https://xemhoadon32.vnpt.vn/Portal/SearchToken', {'xemhoadon32.vnpt.vn'}),
    'misa': ('MISA meInvoice', 'https://www.meinvoice.vn/tra-cuu/', {'www.meinvoice.vn', 'meinvoice.vn'}),
    'fpt': ('FPT.eInvoice', 'https://fpt.vn/einvoice/vi', {'fpt.vn', 'tracuuhoadon.fpt.com.vn'}),
    'asia': ('ASIA Invoice', 'https://asiainvoice.vn/tra-cuu', {'asiainvoice.vn', 'www.asiainvoice.vn', 'tracuu.asiainvoice.vn'}),
}
_ALIASES = {'asia': r'asia\s*invoice|a-invoice', 'viettel': r'viettel|s-invoice',
            'vnpt': r'vnpt\s*invoice|vnpt-invoice', 'misa': 'meinvoice', 'fpt': r'fpt[.\s-]*einvoice'}
_URL = re.compile(r'(?<![\w@./-])(?:https?://[^\s<>"\']+|(?:[a-z0-9-]+\.)+(?:vn|com|net|org)(?![\w.-])(?::[0-9]+)?(?:/[^\s<>"\']*)?)', re.I)
_CODE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{2,79}')
_LABELS = {
    'lookup_code': r'ma tra cuu(?: hoa don| hddt| hd)?|ma so bi mat|ma nhan hoa don|lookup code|invoice code',
    'tax_authority_code': r'ma (?:cua )?co quan thue|ma cqt|tax authority code',
    'invoice_template': r'ky hieu mau so|mau so hoa don|invoice template',
    'invoice_type': r'loai hoa don|invoice type',
}


def lookup_url(value):
    raw = value.strip().rstrip('.,);]')
    if not raw or any(char.isspace() or ord(char) < 33 for char in raw) or '\\' in raw:
        return None
    try:
        parts = urlsplit(raw if '://' in raw else 'https://' + raw)
        host = parts.hostname
        if (parts.scheme not in ('https', 'http') or not host or parts.username is not None
                or parts.password is not None or parts.port is not None
                or not re.fullmatch(r'[a-z0-9-]+(?:\.[a-z0-9-]+)+', host)
                or not host.endswith(('.vn', '.com', '.net', '.org'))):
            return None
    except ValueError:
        return None
    provider = next((key for key, (_, _, hosts) in PORTALS.items() if host in hosts), None)
    path = parts.path.rstrip('/') or '/'
    official = PORTALS[provider][1] if provider else None
    # Never open document-supplied query strings, fragments or redirect paths.
    trusted_path = official and path.casefold() == (urlsplit(official).path.rstrip('/') or '/').casefold()
    return {'value': f'{parts.scheme}://{host}{parts.path}', 'hostname': host,
            'provider_id': provider, 'open_url': official if trusted_path else None}


def extract_lookup(raw, *, metadata=None, xml_bytes=None, qr_url=None):
    metadata = metadata or {}
    evidence = metadata.get('evidence') or {}
    pages = [*(evidence.get('pages') or []), *(metadata.get('lookup_pages') or [])]
    sources = [(entry.get('page'), entry.get('raw_text') or '', entry.get('source', 'ocr'))
               for entry in pages]
    if raw and (metadata.get('source_format') in ('jpg', 'jpeg', 'png') or not any(value for _, value, _ in sources)):
        sources.append((None, raw, 'ocr'))
    candidates = {key: [] for key in (*_LABELS, 'verification_url', 'provider_name')}

    def record(key, value, source, page=None):
        if not value or len(candidates[key]) >= 12:
            return
        extra = lookup_url(value) if key == 'verification_url' else {'value': value}
        if extra and not any(item['value'] == extra['value'] for item in candidates[key]):
            candidates[key].append({**extra, 'source': source, 'page': page})

    if xml_bytes:
        try:
            root = _parse_xml(xml_bytes)
        except (SyntaxError, ValueError):
            root = None
        tags = {'mccqt': 'tax_authority_code', 'khmshdon': 'invoice_template',
                'matracuu': 'lookup_code', 'lookupcode': 'lookup_code',
                'urltracuu': 'verification_url', 'verificationurl': 'verification_url', 'tentctn': 'provider_name'}
        if root is not None and _xml_local_tag(root.tag).casefold() == 'hdon':
            branches = [node for node in root if _xml_local_tag(node.tag).casefold() == 'dlhdon']
            nodes = [entry for branch in branches for entry in branch.iter()]
            nodes.extend(node for node in root if _xml_local_tag(node.tag).casefold() == 'mccqt')
            for node in nodes:
                key = tags.get(_xml_local_tag(node.tag).casefold())
                literal = (node.text or '').strip()
                if key and len(literal) <= 200 and (key not in ('lookup_code', 'tax_authority_code') or _CODE.fullmatch(literal)):
                    record(key, literal, 'xml')

    for page, value, source in sources:
        lines = [normalize('NFC', line.strip()) for line in value.splitlines() if line.strip()]
        for index, line in enumerate(lines):
            plain = _plain(line)
            if re.search(r'tra cuu|look\s*up|invoice code|ma nhan|website|xac minh', plain):
                matching = [(url.group(), line) for url in _URL.finditer(line)]
                if not matching and index + 1 < len(lines) and re.search(r'tra cuu|look\s*up|website', plain):
                    matching = [(url.group(), lines[index + 1]) for url in _URL.finditer(lines[index + 1])]
                for url, _ in matching:
                    record('verification_url', url, source, page)
            if re.search(r'phat hanh boi|phan mem|giai phap hoa don|nen tang hoa don|provided by', plain):
                for provider, pattern in _ALIASES.items():
                    if re.search(pattern, plain):
                        record('provider_name', PORTALS[provider][0], source, page)
            for key, label in _LABELS.items():
                match = re.match(r'^(?:' + label + r')(?:\s*\([^)]*\))?\s*(?:[:：]\s*|$|\s+)', plain)
                if not match:
                    continue
                literal = line[match.end():].strip()
                if not literal and index + 1 < len(lines):
                    literal = lines[index + 1]
                if key == 'invoice_type' and 0 < len(literal) <= 60 or _CODE.fullmatch(literal):
                    record(key, literal, source, page)
    for entry in pages:
        for url in entry.get('lookup_links', []):
            candidate = lookup_url(url)
            if candidate and candidate['open_url']:
                record('verification_url', url, 'pdf_link', entry.get('page'))
    if qr_url:
        candidate = lookup_url(qr_url)
        if candidate and candidate['open_url']:
            record('verification_url', qr_url, 'qr')
    for entry in candidates['verification_url']:
        if entry['provider_id']:
            record('provider_name', PORTALS[entry['provider_id']][0], entry['source'], entry['page'])
    return {
        'version': 1, 'candidates': candidates,
        'coverage_incomplete': bool(evidence.get('truncated') or metadata.get('coverage_incomplete')
                                    or any(entry.get('status') in ('failed', 'partial') for entry in pages)),
    }


def lookup_catalog():
    return [{'id': key, 'name': name, 'url': url} for key, (name, url, _) in PORTALS.items()]


def image_lookup_qr(data):
    from io import BytesIO
    try:
        import cv2
        import numpy as np
        from PIL import Image, ImageOps

        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > 16_000_000:
                return None
            image = ImageOps.exif_transpose(image)
            image.thumbnail((1600, 1600))
            decoded, _, _ = cv2.QRCodeDetector().detectAndDecode(np.array(image.convert('L')))
        parsed = lookup_url(decoded)
        return parsed['open_url'] if parsed else None
    except Exception:
        # QR decoding is optional; native decoder errors cannot fail an upload.
        return None


def supplement_pdf_lookup(data, metadata):
    """Reserve a small footer pass if the main PDF pass missed the last pages."""
    import fitz
    from PIL import Image
    from io import BytesIO
    from time import monotonic
    from .extraction import pytesseract

    evidence = metadata.get('evidence') or {}
    if not evidence.get('truncated') and evidence.get('pages_completed') == evidence.get('total_pages') and evidence.get('pages'):
        return []
    done = {page['page'] for page in evidence.get('pages', []) if page.get('status') == 'completed'
            and page.get('raw_text')}
    result = []
    deadline = monotonic() + 5
    try:
        with fitz.open(stream=data, filetype='pdf') as document:
            for index in range(len(document) - 1, max(-1, len(document) - 13), -1):
                if monotonic() >= deadline or index + 1 in done:
                    continue
                page = document[index]
                footer = fitz.Rect(page.rect.x0, page.rect.y0 + page.rect.height * .65, page.rect.x1, page.rect.y1)
                raw = page.get_text(clip=footer).strip()
                if not raw and footer.width * footer.height * 4 <= 4_000_000:
                    raster = page.get_pixmap(matrix=fitz.Matrix(2, 2), clip=footer, alpha=False)
                    with Image.open(BytesIO(raster.tobytes('png'))) as image:
                        try:
                            raw = pytesseract.image_to_string(image, lang='vie+eng', config='--psm 11',
                                                             timeout=max(.1, deadline - monotonic()))
                        except (OSError, RuntimeError):
                            raw = ''
                if raw:
                    result.append({'page': index + 1, 'raw_text': raw[:4000], 'source': 'pdf_footer'})
    except (OSError, ValueError, RuntimeError):
        pass
    return result


def public_lookup(original, raw='', qr_url=None):
    metadata = original.get('_ocr') or {}
    saved = metadata.get('invoice_lookup') or extract_lookup(raw, metadata=metadata, qr_url=qr_url)
    candidates = {key: list(entries) for key, entries in saved['candidates'].items()}
    attempts = (metadata.get('vision_requests') or {}).get('attempts', {})
    for attempt in attempts.values():
        if attempt.get('status') != 'completed':
            continue
        for key, entry in (attempt.get('proposal') or {}).get('lookup_candidates', {}).items():
            if key in candidates and not any(value['value'] == entry['value'] for value in candidates[key]):
                candidates[key].append(entry)
    candidates['verification_url'] = [
        {**entry, **(lookup_url(entry['value']) or {'open_url': None, 'provider_id': None})}
        for entry in candidates['verification_url']
    ]
    return {**saved, 'candidates': candidates, 'portals': lookup_catalog()}


LOOKUP_AI_FIELDS = {'verification_url', 'lookup_code', 'provider_name', 'tax_authority_code'}


def lookup_ai_value(key, value, evidence):
    if key == 'verification_url':
        parsed = lookup_url(value)
        return parsed if parsed and parsed['open_url'] else None
    if key == 'provider_name':
        for provider, pattern in _ALIASES.items():
            if re.search(pattern, _plain(value)) and re.search(pattern, _plain(evidence)):
                return {'value': PORTALS[provider][0]}
        return None
    return {'value': value} if _CODE.fullmatch(value) else None
