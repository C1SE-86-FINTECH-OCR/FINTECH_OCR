"""Bounded local OCR for printed retail tables with visible ruling lines."""
from io import BytesIO
from itertools import groupby
import re
from statistics import median
from time import monotonic

from . import extraction as parser


def _rules(pixels, positions, along, slopes, *, vertical=False, threshold=.52):
    center = (along[0] + along[-1]) / 2

    def score(position, slope):
        count = 0
        for axis in along:
            point = round(position + (axis - center) * slope)
            count += any(pixels[(p, axis) if vertical else (axis, p)] < 120
                         for p in (point - 1, point, point + 1))
        return count / len(along)

    hits = []
    for position in positions:
        confidence, slope = max((score(position, slope), slope) for slope in slopes)
        if confidence > threshold:
            hits.append((position, confidence, slope))
    return [(y, slope, center) for _, group in groupby(enumerate(hits), lambda entry: entry[1][0] - entry[0])
            for y, _, slope in [max((hit for _, hit in group), key=lambda hit: hit[1])]]


def _at(rule, axis):
    position, slope, center = rule
    return position + slope * (axis - center)


def _grid(gray, page):
    words = [(*box['polygon'][0], *box['polygon'][2], box['text']) for box in page.get('boxes', [])]
    lines = parser._spatial_lines(words)
    for i, line in enumerate(lines):
        labels = [parser._plain(word[4]).strip(' :.,') for word in line]
        if not all(label in labels for label in ('stt', 'ten', 'hang', 'thanh')):
            continue
        first, last = line[labels.index('stt')], line[labels.index('thanh')]
        height = median(word[3] - word[1] for word in line if word[4].isalnum())
        if height <= 0 or last[2] - first[0] < height * 12:
            continue
        top = max(64, round(min(first[1], last[1]) - 2.5*height))
        bottom = min(gray.height - 64, round(top + 25*height))
        for next_line in lines[i+1:]:
            text = parser._plain(' '.join(word[4] for word in next_line))
            if re.search(r'\bbang\s+chu', text):
                bottom = min(bottom, round(min(word[1] for word in next_line)))
                break
        if bottom <= top:
            return None
        across = range(round(first[0]+height), round(last[2]), max(4, round(height*.65)))
        if len(across) < 15:
            return None
        horizontal = _rules(gray.load(), range(top, bottom), across, [k/1000 for k in range(-40, 41, 5)])
        head = (first[1] + first[3]) / 2
        above = [j for j, rule in enumerate(horizontal) if _at(rule, first[0]) < head]
        if not above:
            return None
        horizontal = horizontal[above[-1]:]
        if not 3 <= len(horizontal) <= 15 or min(b[0]-a[0] for a,b in zip(horizontal, horizontal[1:])) < height:
            return None
        down = range(round(horizontal[0][0]+height*.25), round(horizontal[2][0]-height*.5),
                     max(3, round(height*.17)))
        left = max(65, round(first[0]-1.5*height))
        right = min(gray.width-65, round(last[2]+2.4*height))
        vertical = _rules(gray.load(), range(left, right), down, [k/1000 for k in range(-120, 121, 20)],
                          vertical=True, threshold=.75)
        if not 5 <= len(vertical) <= 12 or min(b[0]-a[0] for a,b in zip(vertical, vertical[1:])) < height:
            return None
        return horizontal, vertical, first, last, height
    return None


def reread_ruled_table(data, page):
    """Recover rows only from measured grid cells and labelled printed totals."""
    from PIL import Image, ImageOps
    import pytesseract

    deadline = monotonic() + 9
    try:
        with Image.open(BytesIO(data)) as source, parser._prepare_image(source) as raster:
            with ImageOps.autocontrast(raster.convert('L')) as gray:
                if list(gray.size) != page.get('raster_size') or max(gray.size) > 3200:
                    return [], [], []
                grid = _grid(gray, page)
                if grid is None:
                    return [], [], []
                horizontal, vertical, first, last, height = grid

                def read(row, left, right, *, numeric=False, central=False, mode=7):
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        return '', None
                    top, bottom = horizontal[row:row+2]
                    y = (top[0]+bottom[0])/2
                    x0, x1 = _at(left, y), _at(right, y)
                    x = (x0+x1)/2
                    y0, y1 = _at(top,x), _at(bottom,x)
                    margin = (y1-y0)*.23 if central else height*.2
                    box = (round(x0+height*.18), round(y0+margin), round(x1-height*.18), round(y1-margin))
                    if not (0 <= box[0] < box[2] <= gray.width and 0 <= box[1] < box[3] <= gray.height):
                        return '', None
                    config = f'--psm {mode}'
                    if numeric:
                        config += ' -c tessedit_char_whitelist=0123456789.,'
                    with gray.crop(box) as crop, crop.point(lambda p: 0 if p < 130 else 255) as binary:
                        with ImageOps.expand(binary, border=15, fill=255) as view:
                            raw = pytesseract.image_to_string(view, lang='vie+eng', config=config,
                                                              timeout=min(2, remaining))
                    return ' '.join(raw.split()), list(box)

                pairs = list(zip(vertical, vertical[1:]))
                anchors = {}
                for j, pair in enumerate(pairs):
                    label, _ = read(0, *pair, mode=6)
                    plain = parser._plain(label).strip(' .,;:')
                    aliases = {'sl': 'quantity', 'so luong': 'quantity', 'don gia': 'unit_price',
                               'dvt': 'unit', 'don vi tinh': 'unit'}
                    if plain in aliases:
                        key = aliases[plain]
                        if key in anchors:
                            return [], [], []
                        anchors[key] = j
                y = (first[1]+first[3])/2
                descriptions = [j for j,(left,right) in enumerate(pairs)
                                if _at(left,y) <= first[2] + height < _at(right,y)]
                x = (last[0]+last[2])/2
                y = (last[1]+last[3])/2
                totals = [j for j,(left,right) in enumerate(pairs) if _at(left,y)<x<_at(right,y)]
                if len(descriptions) != 1 or totals != [len(pairs)-1] or 'unit_price' not in anchors:
                    return [], [], []
                anchors.update(description=descriptions[0], amount=totals[0])
                if not anchors['description'] < anchors['unit_price'] < anchors['amount'] or len(set(anchors.values())) != len(anchors):
                    return [], [], []

                rows, evidence, summary = [], [], []
                for row in range(1, len(horizontal)-1):
                    label, _ = read(row, vertical[1], vertical[-2], central=True)
                    label = parser._plain(label)
                    summary_label = next((key for key in ('tong tien hang', 'chiet khau', 'tong cong', 'tong thanh toan')
                                          if re.search(r'\b'+key+r'\b',label)), None)
                    if summary_label:
                        literal, _ = read(row, *pairs[anchors['amount']], numeric=True, central=True)
                        if parser._decimal_money(literal) is not None:
                            summary.append((summary_label, literal))
                        continue
                    if summary:
                        continue
                    cells = {key: read(row, *pairs[column], numeric=key not in ('description','unit'),
                                       central=key != 'unit', mode=6 if key == 'unit' else 7)
                             for key,column in anchors.items()}
                    name = cells['description'][0].strip(' []|.,:;')
                    amount = parser._decimal_money(cells['amount'][0])
                    price = parser._decimal_money(cells['unit_price'][0])
                    quantity = parser._spatial_quantity(cells.get('quantity', ('', None))[0])
                    if (not re.search(r'[^\W\d_]', name) or amount is None
                            or (price is None and quantity is None)):
                        continue
                    rows.append({'line_no': len(rows)+1, 'description': name[:2000], 'amount': amount,
                                 'unit': cells.get('unit', ('', None))[0][:30] or None,
                                 'quantity': quantity, 'unit_price': price})
                    evidence.append({'line_no': len(rows), 'source': 'ruled-grid', 'page': page['page'],
                                     'state': 'extracted', 'cells': cells})
                roles = {key for key,_ in summary}
                summary_lines = [f'{"tong thanh toan" if key == "tong cong" else key}: {value}'
                                 for key,value in summary
                                 if key != 'tong cong' or 'tong tien hang' in roles]
                return rows, evidence, summary_lines
    except (OSError, ValueError, RuntimeError, IndexError):
        return [], [], []
