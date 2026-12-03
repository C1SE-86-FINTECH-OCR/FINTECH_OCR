"""Source-backed retail extraction for the existing current OCR pipeline."""
from datetime import date
from decimal import Decimal
import re
from statistics import median
from time import monotonic

from . import extraction as parser


_TITLE = r'(?:hoa don ban (?:hang|le)|phieu ban hang|sales (?:receipt|invoice)|retail receipt)'
_MERCHANT = r'(?:npp|nha phan phoi|cua hang|tap hoa|sieu thi|nha hang|cong ty)\b'
_OPTIONAL_FIELDS = {
    'invoice_number': r'(?:ma|so) (?:hoa don|hd|bill|phieu)|(?:receipt|invoice) (?:no\.?|number)',
    'seller_name': r'ten (?:cua hang|nguoi ban)|don vi ban hang|supplier|merchant',
    'buyer_name': r'(?:ten )?khach hang|t[e€]n kh|kh|nguoi mua(?: hang)?|customer(?: name)?|buyer',
    'seller_address': r'dia chi(?: cua hang| nguoi ban)?|address',
    'goods_total': r'(?:tong cong |tong |cong )tien hang(?: hoa)?|goods total|merchandise total',
    'pre_tax_amount': r'(?:tong )?tien(?: hang)? truoc thue|(?:sub)?total before tax|pre-tax (?:amount|total)',
    'discount_amount': r'(?:tong )?(?:tien )?(?:giam(?: gia)?|chiet khau)|(?:total |invoice )?discount',
    'payable_amount': r'(?:tong (?:cong )?(?:tien )?)?(?:phai )?thanh toan|tong tien phai tra|'
                      r'amount due|total (?:payable|payment|amount)|grand total',
    'paid_amount': r'(?:so )?(?:tien )?da thanh toan|(?:so )?tien da tra|amount paid|paid amount',
}
_MONEY = {'goods_total', 'pre_tax_amount', 'discount_amount', 'payable_amount', 'paid_amount'}
_DATE_TIME = re.compile(
    r'^(?:(?:ngay(?: gio| lap)?|date(?: and time)?)\s*[:：-]?\s*)?'
    r'(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})(?:\s+([01]?\d|2[0-3]):([0-5]\d))?$'
)
_ADDRESS_LINE = re.compile(r'^\d+[a-z]?(?:[/-]\d+[a-z]?)*\s+[^\W\d_].*,\s*[^\W\d_]', re.I)
_TABLE_STOP = re.compile(r'^(?:t[oe]ng\b|cong tien|giam\b|chiet khau|thanh toan|tien\b|vat\b|'
                         r'thue\b|discount\b|subtotal\b|total\b|amount (?:paid|due)|cash\b)')


def _split_label(line):
    match = re.fullmatch(r'(.{1,70}?)\s*[:：]\s*(.*)', line)
    if match:
        return parser._plain(match[1]).strip(), match[2].strip()
    return '', ''


def _field_observations(raw_lines, layout_lines, title_index):
    found = {key: [] for key in (*_OPTIONAL_FIELDS, 'invoice_date', 'invoice_time')}
    lines = [*raw_lines, '', *layout_lines]
    header_start = max(0, title_index-60) if title_index is not None else 0

    def add(key, value, *source):
        found[key].append({'value': value, 'lines': list(source),
                           'source': 'text' if index < len(raw_lines) else 'layout'})

    buyer_area = False
    for index, line in enumerate(lines):
        plain = parser._plain(line)
        label, literal = _split_label(line)
        if (title_index is not None and title_index - 8 <= index <= title_index + 4
                and index < len(raw_lines) and label in ('so', 'se')
                and re.fullmatch(r'[A-Za-z]{1,10}[-/]?\d{3,}', literal)):
            add('invoice_number', literal, line)
        issued = _DATE_TIME.fullmatch(plain)
        if issued:
            try:
                day = date(int(issued[3]), int(issued[2]), int(issued[1])).isoformat()
            except ValueError:
                day = None
            add('invoice_date', day, line)
            if issued[4]:
                add('invoice_time', f'{int(issued[4]):02d}:{issued[5]}', line)
            if day is not None and index < len(raw_lines) and (title_index is None or index > title_index):
                before = raw_lines[max(header_start, index-10):index]
                boundary = max((n for n, line in enumerate(before) if line == '<Page>'), default=-1)
                nearby = [value for value in before[boundary+1:] if value][-4:]
                codes = [value for value in nearby if re.fullmatch(r'[A-Za-z]{1,10}[-/]?\d{3,}', value)]
                for code in codes:
                    add('invoice_number', code, code, line)
        elif index < 10 and re.match(r'^(?:ngay(?: gio| lap)?|date)\s*[:：]', plain):
            add('invoice_date', None, line)
        if label in ('gio', 'time'):
            clock = re.fullmatch(r'([01]?\d|2[0-3]):([0-5]\d)', literal)
            add('invoice_time', f'{int(clock[1]):02d}:{clock[2]}' if clock else None, line)
        if (header_start <= index < (title_index if title_index is not None else 8)
                and re.match(_MERCHANT, plain) and not label):
            add('seller_name', line, line)
            if index + 1 < len(lines) and _ADDRESS_LINE.match(lines[index + 1]):
                add('seller_address', lines[index + 1], line, lines[index + 1])
        for field, pattern in _OPTIONAL_FIELDS.items():
            if field == 'discount_amount' and plain == 'giam':
                label = plain
            if not re.fullmatch(pattern, label):
                # A plain label followed by an exact number is common on thermal receipts.
                money_line = re.fullmatch(r'(' + pattern + r')\s+([0-9][0-9., ]*)', plain) if field in _MONEY else None
                if money_line:
                    value = parser._decimal_money(money_line[2])
                    add(field, str(value) if value is not None else None, line)
                continue
            evidence = [line]
            if not literal and field in _MONEY and index + 1 < len(lines):
                following = next((value for value in lines[index+1:index+5] if value), '')
                if parser._decimal_money(following) is not None:
                    literal = following
                    evidence.append(literal)
            if field == 'buyer_name':
                buyer_area = True
            if field == 'seller_address' and buyer_area and label not in ('dia chi cua hang', 'dia chi nguoi ban'):
                continue
            if field in _MONEY:
                value = parser._decimal_money(literal)
                add(field, str(value) if value is not None else None, *evidence)
            elif field == 'invoice_number':
                value = literal if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9/-]{2,49}', literal) and re.search(r'\d', literal) else None
                add(field, value, line)
            else:
                add(field, literal[:1000 if field=='seller_address' else 255] or None, line)

    if not found['goods_total'] and found['discount_amount'] and found['payable_amount']:
        # A short “Tổng cộng” is the goods total only in an explicitly ordered
        # gross / discount / payable summary. It never becomes pre-tax money.
        gross_pattern = r'(?:tong|teng) cong\s*[:：]?\s*([\d., ]*)'
        gross = [(index, match[1]) for index, line in enumerate(raw_lines)
                 if (match := re.fullmatch(gross_pattern, parser._plain(line)))]
        if len(gross) == 1:
            index, literal = gross[0]
            later = [parser._plain(line) for line in raw_lines[index+1:] if line]
            discount_at = next((n for n, line in enumerate(later) if re.match(r'^giam\b|^chiet khau\b', line)), None)
            payable_at = next((n for n, line in enumerate(later) if re.match(r'^thanh toan\b|^tong tien phai tra\b', line)), None)
            if discount_at is not None and payable_at is not None and discount_at < payable_at:
                following = next((line for line in raw_lines[index+1:] if line), '') if not literal else ''
                value = parser._decimal_money(literal or following)
                source = [raw_lines[index], following] if following else [raw_lines[index]]
                add('goods_total', str(value) if value is not None else None, *source)

    fields = {}
    for key, candidates in found.items():
        values = {Decimal(entry['value']) if key in _MONEY else entry['value']
                  for entry in candidates if entry['value'] is not None}
        state = ('conflict' if len(values) > 1 else 'extracted' if values else
                 'unreadable' if candidates else 'not_observed')
        value = next(iter(values)) if len(values) == 1 else None
        fields[key] = {'value': str(value) if isinstance(value, Decimal) else value,
                       'state': state, 'evidence': candidates}
    return fields


def _table_rows(lines):
    """Read rows only below a printed column header, without requiring STT."""
    columns = None
    pending = []
    rows, evidence = [], []
    for line in lines:
        if columns is not None and _TABLE_STOP.search(parser._plain(line)):
            break
        cells = parser._ocr_table_cells(line) or re.split(r'\s{2,}', line)
        header_cells = ['Description' if parser._plain(cell).strip() in ('ten san pham', 'san pham') else cell for cell in cells]
        header = parser._line_item_header(header_cells) if len(cells) > 1 else None
        if header:
            columns = header
            pending = []
            continue
        if columns is None:
            continue
        if len(cells) == 1:
            if re.match(r'^[^\W\d_]', line) and not re.search(r'[:：]', line) and len(pending) < 2:
                pending.append(line)
            else:
                pending = []
            continue
        if len(cells) == max(index for index in columns.values() if index is not None):
            if pending and columns['description'] == 0:
                cells = ['', *cells]
        if max(columns['description'], columns['amount']) >= len(cells):
            pending = []
            continue

        def cell(key):
            index = columns[key]
            return cells[index].strip() if index is not None and index < len(cells) else ''

        description = ' '.join([*pending, cell('description')]).strip()
        quantity_literal, unit = cell('quantity'), cell('unit')[:30] or None
        combined = re.fullmatch(r'(\d+(?:[.,]\d+)?)\s+([^\W\d_][^\d]*)', quantity_literal)
        if combined and (unit is None or columns['unit'] == columns['quantity']):
            quantity_literal, unit = combined[1], combined[2].strip()[:30]
        quantity = parser._spatial_quantity(quantity_literal)
        amount = parser._decimal_money(cell('amount'))
        unit_price = parser._decimal_money(cell('unit_price'))
        source = [*pending, line]
        pending = []
        numeric_cells = (cell('quantity'), cell('unit_price'), cell('amount'))
        if not description or not re.search(r'[^\W\d_]', description) or not any(numeric_cells):
            continue
        rows.append({'line_no': len(rows)+1, 'description': description[:2000],
                     'quantity': quantity, 'unit': unit,
                     'unit_price': unit_price, 'amount': amount})
        evidence.append({'line_no': len(rows), 'lines': source,
                         'state': 'unreadable' if any(cell(key) and value is None for key, value in (
                             ('quantity', quantity), ('unit_price', unit_price), ('amount', amount))) else 'extracted'})
    return rows, evidence


def _layout_lines(page):
    words = [(*box['polygon'][0], *box['polygon'][2], box['text']) for box in page.get('boxes', [])]
    for row in parser._spatial_lines(words):
        gap = 1.25 * median(max(1, word[3]-word[1]) for word in row)
        cells = [row[0][4]]
        for left, right in zip(row, row[1:]):
            if right[0]-left[2] > gap:
                cells.append(right[4])
            else:
                cells[-1] += ' ' + right[4]
        yield ' | '.join(cells)


_RETAIL_COLUMNS = ('description', 'quantity', 'unit', 'unit_price', 'amount')
_UNITS = {'thung', 'hop', 'chai', 'lon', 'cai', 'goi', 'tui', 'kg', 'g', 'lit', 'l', 'bo', 'chiec'}


def _confirmed_description(original_lines, alternatives):
    """Keep each source line unless both crop views corroborate its tokens."""
    first, second = (value.splitlines() for value in alternatives)
    if len(first) != len(original_lines) or len(second) != len(original_lines):
        return ' '.join(original_lines), False
    parts, supported = [], []
    for original, gray, binary in zip(original_lines, first, second):
        # Border fragments can be read as opening/closing quotes. Strip them
        # only from crop candidates, then require the original line to agree.
        gray = gray.strip('‘’“”"').strip()
        binary = binary.strip('‘’“”"').strip()
        matches = parser._plain(original) == parser._plain(gray) == parser._plain(binary)
        parts.append(gray if matches else original)
        supported.append(matches)
    return ' '.join(parts), all(supported)


def _cell_observation(literal, alternatives, regions, *, resolved, reviewed):
    """Describe source presence and OCR disagreement without changing the value."""
    def tokens(text):
        return re.findall(r'[a-z0-9]+', parser._plain(text))

    candidates = {tuple(parts) for text in [literal, *alternatives] if (parts := tokens(text))}
    if resolved:
        state = 'extracted'
    elif not candidates:
        state = 'not_observed'
    elif len(candidates) > 1:
        state = 'conflict'
    elif reviewed:
        state = 'unreadable'
    else:
        state = 'not_assessed'
    return {'state': state, 'source_observed': bool(candidates), 'boxes': regions}


def _image_table_rows(page, read_cells):
    """Recover an aligned grid when ruling lines fragmented the OCR header."""
    words = [(*box['polygon'][0], *box['polygon'][2], box['text']) for box in page.get('boxes', [])]
    bands = parser._spatial_lines(words)
    for index, band in enumerate(bands):
        tokens = [re.sub(r'[^a-z0-9]', '', parser._plain(word[4])) for word in band]
        name = next((n for n in range(len(tokens)-1) if tokens[n:n+2] in (['ten','hang'], ['ten','san'])), None)
        anchors = [next((n for n, token in enumerate(tokens) if token in labels), None) for labels in (
            {'sl', 'soluong'}, {'dvt', 'unit'}, {'gia', 'dongia', 'price'}, {'thanh', 'phanh', 'rhanh', 'amount'},
        )]
        if name is None or any(anchor is None for anchor in anchors) or [name, *anchors] != sorted(set([name, *anchors])):
            continue
        starts = [band[k][0] for k in (name, *anchors)]
        height = median(word[3]-word[1] for word in band)
        if height <= 0 or min(right-left for left,right in zip(starts,starts[1:])) <= height:
            continue
        ends = [(band[name+1][2]+starts[1])/2]
        ends.extend((band[left][2]+band[right][0])/2 for left,right in zip(anchors,anchors[1:]))
        left = starts[0] - height
        weak_header = tokens[anchors[-1]] not in ('thanh', 'amount')
        break
    else:
        return [], []

    rows, evidence, previous_name = [], [], []
    for band in bands[index+1:]:
        text = ' '.join(word[4] for word in band)
        if re.search(r'\b(?:t[oe]ng\s+c[oe]ng|giam|thanh toan|discount|subtotal|amount due)\b', parser._plain(text)):
            break
        cells = [[] for _ in _RETAIL_COLUMNS]
        for word in band:
            if word[0] >= left:
                column = sum((word[0]+word[2])/2 >= edge for edge in ends)
                cells[column].append(word)
        literals = [' '.join(word[4] for word in cell) for cell in cells]
        quantity = parser._spatial_quantity(literals[1])
        amount = parser._decimal_money(literals[4])
        if quantity is None or amount is None:
            if literals[0] and not any(literals[1:]) and re.search(r'[^\W\d_]', literals[0]):
                previous_name = cells[0]
            continue
        name_words = cells[0]
        if previous_name and min(word[1] for word in band)-max(word[3] for word in previous_name) < 2.5*height:
            name_words = previous_name + name_words
        previous_name = []
        if not name_words:
            continue
        name_bands = parser._spatial_lines(name_words)
        name_lines = [' '.join(word[4] for word in part) for part in name_bands]
        description = ' '.join(name_lines)
        unit = literals[2] if parser._plain(literals[2]) in _UNITS else None
        price = parser._decimal_money(literals[3])
        source_cells = dict(zip(_RETAIL_COLUMNS, literals))
        source_cells['description'] = description
        reads = {}
        description_confirmed = False
        top = min(w[1] for w in cells[1]+cells[4])
        bottom = max(w[3] for w in cells[1]+cells[4])
        requests = {}
        if price is None:
            requests['unit_price'] = (ends[2], top-.35*height, ends[3], bottom+.35*height)
        if unit is None:
            requests['unit'] = (ends[1], top-.35*height, ends[2], bottom+.35*height)
        if len(name_bands) <= 2:
            centers = [median((w[1]+w[3])/2 for w in part) for part in name_bands]
            vertical = [min(w[1] for w in name_words)-.3*height,
                        *((a+b)/2 for a,b in zip(centers,centers[1:])),
                        max(w[3] for w in name_words)+.3*height]
            requests['description'] = [
                (left, y0, min(ends[0], max(w[2] for w in part)+.6*height), y1)
                for part, y0, y1 in zip(name_bands, vertical, vertical[1:])
            ]
        if read_cells is not None and not rows:
            try:
                reads = read_cells(requests)
            except (OSError, RuntimeError, ValueError):
                reads = {}
            for key, alternatives in reads.items():
                if len(alternatives) != 2 or not all(alternatives):
                    continue
                first, second = alternatives
                if key == 'description':
                    description, description_confirmed = _confirmed_description(name_lines, alternatives)
                elif key == 'unit' and parser._plain(first) == parser._plain(second) and parser._plain(first) in _UNITS:
                    unit = first
                elif key == 'unit_price':
                    first_price, second_price = parser._decimal_money(first), parser._decimal_money(second)
                    if first_price is not None and first_price == second_price and quantity*first_price == amount:
                        price = first_price
        rows.append({'line_no': len(rows)+1, 'description': description, 'quantity': quantity,
                     'unit': unit, 'unit_price': price, 'amount': amount})
        cell_observations = {
            'description': _cell_observation(source_cells['description'], reads.get('description', []),
                                             requests.get('description', []), resolved=description_confirmed,
                                             reviewed='description' in reads),
            'unit': _cell_observation(source_cells['unit'], reads.get('unit', []),
                                      [requests['unit']] if 'unit' in requests else [],
                                      resolved=unit is not None, reviewed=bool(source_cells['unit'])),
            'unit_price': _cell_observation(source_cells['unit_price'], reads.get('unit_price', []),
                                            [requests['unit_price']] if 'unit_price' in requests else [],
                                            resolved=price is not None, reviewed='unit_price' in requests),
        }
        evidence.append({'line_no': len(rows), 'source': 'layout', 'page': page['page'],
                         'cells': source_cells, 'crop_reads': reads, 'cell_observations': cell_observations,
                         'state': 'unreadable' if (
                             unit is None or price is None or not description_confirmed or weak_header) else 'extracted'})
    return rows, evidence


def _trim_vertical_rules(gray):
    """Trim only long dark strokes near the outer crop edges."""
    width, height = gray.size
    edge = int(width*.12)
    pixels = gray.load()
    left_rules = [x for x in range(edge) if sum(pixels[x,y] < 105 for y in range(height)) >= .72*height]
    right_rules = [x for x in range(width-edge, width) if sum(pixels[x,y] < 105 for y in range(height)) >= .72*height]
    left = max(left_rules)+2 if left_rules else 0
    right = min(right_rules)-1 if right_rules else width
    return gray.crop((left, 0, right, height))


def reread_image_cells(data, requests):
    """Two distinct pixel views per measured line, with a shared deadline."""
    from io import BytesIO
    from PIL import Image, ImageOps
    import pytesseract

    output = {}
    deadline = monotonic() + 8
    with Image.open(BytesIO(data)) as image, parser._prepare_image(image) as prepared:
        for key, request in requests.items():
            if monotonic() >= deadline:
                break
            views = [[], []]
            for x0, y0, x1, y1 in request if key == 'description' else (request,):
                bounds = (max(0, int(x0)), max(0, int(y0)), min(prepared.width, int(x1)), min(prepared.height, int(y1)))
                if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
                    continue
                if (bounds[2]-bounds[0])*(bounds[3]-bounds[1]) > 250_000:
                    continue
                with prepared.crop(bounds) as crop, ImageOps.autocontrast(crop.convert('L')) as gray, _trim_vertical_rules(gray) as clean:
                    config = '--psm 7'
                    if key == 'unit_price':
                        config += ' -c tessedit_char_whitelist=0123456789.,'
                    for index, scale in enumerate((2, 3)):
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            break
                        with clean.resize((clean.width*scale, clean.height*scale), Image.Resampling.LANCZOS) as enlarged:
                            if index:
                                with enlarged.point(lambda p: 0 if p < 155 else 255) as threshold:
                                    view = ImageOps.expand(threshold, border=20, fill=255)
                            else:
                                view = ImageOps.expand(enlarged, border=20, fill=255)
                            with view:
                                try:
                                    literal = pytesseract.image_to_string(view, lang='vie+eng', config=config,
                                                                        timeout=min(2, remaining))
                                except (RuntimeError, OSError, pytesseract.TesseractError):
                                    break
                                views[index].append(' '.join(literal.split()))
            output[key] = ['\n'.join(lines) for lines in views]
    return output


def extract_retail(raw, fields, items, pages, *, read_cells=None, read_grid=None):
    """Return projections and a versioned audit record for a supported bill."""
    if fields.get('document_type') == 'einvoice':
        return None
    lines = [line.strip() for line in parser.current_document_text(raw, preserve_line_gaps=True).replace('\f','\n<Page>\n').splitlines()]
    if not any(lines):
        return None
    visual_pages = [(page['page'], list(_layout_lines(page))) for page in pages if page.get('boxes')]
    financial_patterns = re.compile(r'^(?:' + '|'.join(_OPTIONAL_FIELDS[key] for key in sorted(_MONEY)) + r')\b')
    layout_financial = [line.replace(' | ', ' ') for _, visual_lines in visual_pages for line in visual_lines
                        if financial_patterns.match(parser._plain(line))]
    title_index = next((index for index,line in enumerate(lines)
                        if re.match(_TITLE + r'\s*(?:$|[:：#])', parser._plain(line))), None)
    observations = _field_observations(lines, layout_financial, title_index)
    rows, item_evidence = _table_rows(lines)
    layout = [(page, *_table_rows(visual_lines)) for page, visual_lines in visual_pages]
    layout_rows = [row for _, page_rows, _ in layout for row in page_rows]
    if not rows and layout_rows:
        rows = [{**row, 'line_no': index} for index, row in enumerate(layout_rows, 1)]
        item_evidence = [{**entry, 'line_no': index, 'page': page, 'source': 'layout'}
                         for index, (page, entry) in enumerate(
                             ((page, entry) for page, _, entries in layout for entry in entries), 1)]
    explicit = title_index is not None
    inferred = (observations['payable_amount']['state'] != 'not_observed'
                and (bool(rows or items) or any(re.search(r'\b(?:ten hang|ten san pham|description)\b', parser._plain(line))
                                                  for line in lines))
                and all(observations[key]['value'] is not None for key in ('invoice_number', 'invoice_date')))
    if not (explicit or inferred):
        return None
    if not rows:
        image_page = next((page for page in pages if page.get('source') == 'image-ocr'), None)
        if image_page is not None:
            rows, item_evidence = _image_table_rows(image_page, read_cells)
            if not rows and read_grid is not None:
                recovered, evidence, summary = read_grid(image_page)
                if recovered:
                    rows, item_evidence = recovered, evidence
                    observations = _field_observations(lines, [*layout_financial, *summary], title_index)

    incoming = {'document_type': 'bill'}
    for key in ('invoice_number', 'invoice_date', 'seller_name', 'buyer_name'):
        observation = observations[key]
        if observation['value'] is not None:
            incoming[key] = date.fromisoformat(observation['value']) if key == 'invoice_date' else observation['value']
        elif observation['state'] == 'conflict':
            incoming[key] = None
    for observed_key, model_key in (('pre_tax_amount', 'subtotal'), ('payable_amount', 'total_amount')):
        value = observations[observed_key]['value']
        incoming[model_key] = Decimal(value) if value is not None else None
    projection = {**fields, **incoming}
    model_fields = {'pre_tax_amount': 'subtotal', 'payable_amount': 'total_amount'}
    findings = [{'code': 'RETAIL_FIELD_' + observation['state'].upper(), 'field': model_fields.get(key, key),
                 'requires_review': True}
                for key, observation in observations.items() if observation['state'] in ('conflict', 'unreadable')]
    def row_signature(row):
        return (parser._plain(row['description']), parser._plain(row['unit'] or ''),
                row['quantity'], row['unit_price'], row['amount'])

    if rows and layout_rows and list(map(row_signature, rows)) != list(map(row_signature, layout_rows)):
        findings.append({'code': 'RETAIL_ITEM_SOURCE_CONFLICT', 'field': 'items', 'requires_review': True})
        if item_evidence and item_evidence[0].get('source') != 'layout':
            rows = []
    if any(entry['state'] == 'unreadable' for entry in item_evidence):
        findings.append({'code': 'RETAIL_ITEM_UNREADABLE', 'field': 'items', 'requires_review': True})
    if observations['payable_amount']['value'] is None and observations['payable_amount']['state'] == 'not_observed':
        findings.append({'code': 'RETAIL_PAYABLE_NOT_OBSERVED', 'field': 'payable_amount', 'requires_review': True})
    total_keys = ('goods_total', 'discount_amount', 'payable_amount')
    if (all(observations[key]['value'] is not None for key in total_keys)
            and not any(fields.get(key) is not None for key in ('vat_amount', 'vat_rate'))
            and not re.search(r'\b(?:phu thu|phu phi|surcharge|service charge)\b', parser._plain(raw))):
        goods, discount, payable = (Decimal(observations[key]['value']) for key in total_keys)
        if goods - discount != payable:
            findings.append({'code': 'RETAIL_TOTAL_CHECK_CONFLICT', 'field': 'total_amount', 'requires_review': True})
    return projection, rows if rows or item_evidence else items, {
        'version': 1, 'kind': 'retail_sale', 'classification': 'printed_title' if explicit else 'receipt_structure',
        'fields': observations, 'items': item_evidence,
    }, findings
