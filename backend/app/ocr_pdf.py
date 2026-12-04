"""Bounded, page-local PDF extraction for the existing local OCR branch."""
from time import monotonic
import io
import re

from . import extraction as parser
from .invoice_financials import (
    PAGE_FINANCIAL_SUMMARY as _PAGE_SUMMARY, decimal, observe, reference_line_indices,
)


# The former document limits are batch limits. Raster memory is still bounded
# to one page; the document also has explicit CPU, text and result-size bounds.
BATCH_PAGES = parser.MAX_OCR_PAGES
BATCH_CHARACTERS = parser.MAX_OCR_TEXT_CHARS
MAX_DOCUMENT_PAGES = 120
MAX_DOCUMENT_CHARACTERS = 600_000
MAX_DOCUMENT_SECONDS = 300
MAX_DOCUMENT_WORDS = 60_000
MAX_DOCUMENT_ITEMS = 10_000

_FINAL_SUMMARY = re.compile(
    r'\b(?:tong\s+tien\s+(?:phai\s+)?thanh\s+toan|tong\s+cong\s+thanh\s+toan|'
    r'tong\s+thanh\s+toan|grand\s+total|amount\s+due|total\s+payment|payable\s+amount)\b')
_PAGE_NUMBER = re.compile(r'^\s*(?:trang|page)\s+\d+\s*(?:(?:/|of|tren)\s*\d+)?\s*$', re.I)


def _bounded_text(text, stage):
    """Apply the existing batch bound without requiring an experimental parser."""
    if len(text) < BATCH_CHARACTERS:
        return text
    retained = text[:max(0, text.rfind('\n', 0, BATCH_CHARACTERS + 1))]
    parser._coverage_finding('OCR_TEXT_LIMIT_REACHED',
        'Văn bản trang vượt giới hạn; giữ các dòng hoàn chỉnh và yêu cầu đối chiếu phần chưa đọc.',
        stage=stage, text_limit=BATCH_CHARACTERS, recognized_characters=len(text),
        retained_characters=len(retained))
    return retained


def _has_item_header(line):
    identify = getattr(parser, '_is_unstructured_item_header', None)
    if identify:
        return bool(identify(line))
    cells = parser._ocr_table_cells(line)
    return bool(cells and parser._line_item_header(cells))


def _item_words(words):
    # Filter only parser input; retain the unmodified OCR boxes as evidence.
    retained = []
    for row in parser._spatial_lines(words):
        line = parser._plain(' '.join(str(word[4]) for word in row))
        if not (_PAGE_SUMMARY.search(line) or _PAGE_NUMBER.fullmatch(line)):
            retained.extend(row)
    return retained


def _item_text(text):
    return '\n'.join(line for line in text.splitlines()
                     if not (_PAGE_SUMMARY.search(parser._plain(line))
                             or _PAGE_NUMBER.fullmatch(parser._plain(line))))


def _extract_pdf_grid_items(page, line_offset=0):
    """Extract rows from a ruled PDF table using PyMuPDF's cell geometry."""
    try:
        tables = page.find_tables().tables
    except (AttributeError, RuntimeError, ValueError):
        return []
    result = []
    for table in tables:
        matrix = table.extract()
        if not matrix:
            continue
        header_end = None
        columns = {}
        for end in range(1, min(len(matrix), 4) + 1):
            joined = []
            for index in range(max(map(len, matrix[:end]))):
                joined.append(' '.join(str(row[index] or '') for row in matrix[:end] if index < len(row)))
            normalized = [' '.join(parser._plain(value).split()) for value in joined]
            mapped = {}
            for index, value in enumerate(normalized):
                if not value:
                    continue
                if any(term in value for term in ('ten hang', 'description', 'product')):
                    mapped['description'] = index
                elif any(term in value for term in ('don vi', 'dvt', 'unit')) and 'unit price' not in value:
                    mapped['unit'] = index
                elif any(term in value for term in ('so luong', 'quantity', 'qty')) or value.strip() in ('sl', 'so'):
                    mapped['quantity'] = index
                elif 'don gia' in value or 'unit price' in value:
                    mapped['unit_price'] = index
                elif (value.strip() in ('thanh tien', 'amount', 'invoice total')
                      or value.strip().startswith('thanh tien ')) and 'sau thue' not in value:
                    mapped['amount'] = index
            if 'description' in mapped and 'amount' in mapped:
                columns, header_end = mapped, end
                break
        if header_end is None:
            continue
        for row in matrix[header_end:]:
            def value(key):
                index = columns.get(key)
                return str(row[index] or '').strip() if index is not None and index < len(row) else ''
            description = ' '.join(value('description').split()).strip(' |_:;=—-.')
            plain_description = parser._plain(description)
            if (not description or not any(char.isalpha() for char in plain_description)
                    or _PAGE_SUMMARY.search(plain_description)
                    or re.match(r'^(?:stt|no|tong|cong tien|thanh tien|vat|thue|hang hoa khuyen mai)', plain_description)):
                continue
            amount = parser._decimal_money(value('amount'))
            quantity = parser._spatial_quantity(value('quantity'))
            unit_price = parser._decimal_money(value('unit_price'))
            unit = value('unit').strip(' |_:;=—-.') or None
            if amount is None and quantity is None and unit_price is None and unit is None:
                continue
            result.append({'line_no': line_offset + len(result) + 1, 'description': description[:2000],
                           'unit': unit, 'quantity': quantity, 'unit_price': unit_price, 'amount': amount})
    return result


def _apply_summary_tax(fields, page, findings):
    """Resolve printed summary fields, keeping text/layout disagreements empty."""
    raw = page['raw_text']
    text = observe(raw, parser._decimal_money, {'pages': [page]})
    # The flattened text supplies the reference boundaries. If it contains a
    # related invoice, do not assign unscoped visual rows to the current one.
    visual = {}
    if page.get('boxes') and not reference_line_indices(raw.splitlines()):
        visual_page = {key: page[key] for key in ('page', 'boxes')}
        visual = observe('', parser._decimal_money, {'pages': [visual_page]}, link_next_line=False)
        page['summary_layout_observations'] = [
            {**entry, 'source': 'pdf-layout'}
            for entry in visual['observations'] if entry['scope'] in ('summary', 'document')
            and (entry['value'] is not None or entry['rate'] is not None)
        ]
        page['summary_layout_tax_groups'] = visual['tax_groups']
    observations = [entry for context in (text, visual) for entry in context.get('observations', [])
                    if entry['scope'] == 'summary']
    rates = {rate for rate in (
        *(decimal(entry['rate']) for entry in observations if entry['role'] == 'vat_rate'),
        *(decimal(group['rate']) for context in (text, visual) for group in context.get('tax_groups', [])),
    ) if rate is not None and 0 <= rate <= 100}
    if len(rates) > 1:
        # A row explicitly tied to a rate is not the document VAT amount.
        observations = []
        for context in (text, visual):
            entries = context.get('observations', [])
            rated_lines = {entry['line'] for entry in entries if entry['role'] == 'vat_rate' and entry['rate'] is not None}
            rated_lines.update(group['line'] for group in context.get('tax_groups', []))
            observations.extend(entry for entry in entries if entry['scope'] == 'summary'
                                and not (entry['role'] == 'vat' and
                                         (entry['rate'] is not None or entry['line'] in rated_lines)))
    for field, role, member in (('subtotal', 'subtotal', 'value'),
                                ('vat_rate', 'vat_rate', 'rate'),
                                ('vat_amount', 'vat', 'value'),
                                ('total_amount', 'payable', 'value')):
        if any(entry.get('field') == field and 'CONFLICT' in entry.get('code', '') for entry in findings):
            continue
        related = [entry for entry in observations if entry['role'] == role]
        values = {value for entry in related if (value := decimal(entry[member])) is not None}
        if field == 'vat_rate':
            values = rates.copy()
        if field == 'vat_amount' and len(rates) > 1 and not values:
            if fields.get(field) is not None:
                fields[field] = None
                findings.append({'code': 'PDF_FINANCIAL_VALUE_AMBIGUOUS', 'field': field,
                                 'page': page['page'], 'requires_review': True})
            continue
        if not values and not any(entry.get('explicit_label') for entry in related):
            continue
        existing = decimal(fields.get(field))
        if values and existing is not None and not (field == 'vat_amount' and len(rates) > 1):
            values.add(existing)
        if len(values) == 1:
            fields[field] = next(iter(values))
        else:
            fields[field] = None
            findings.append({
                'code': 'PDF_FINANCIAL_SOURCE_CONFLICT' if values else 'PDF_FINANCIAL_VALUE_AMBIGUOUS',
                'field': field, 'page': page['page'], 'requires_review': True,
                'observed_values': [str(value) for value in sorted(values)],
            })


def _document_fields(pages, total_pages, findings):
    raw = '\n\f\n'.join(page['raw_text'] for page in pages)
    fields = parser.extract_fields(raw, 'pdf')
    # Page-local coordinates disambiguate two party columns before generic text
    # order can associate a buyer's tax label with the seller's numeric cell.
    for page in pages:
        words = [(box['polygon'][0][0],box['polygon'][0][1],
                  box['polygon'][2][0],box['polygon'][2][1],box['text'])
                 for box in page.get('boxes',[])]
        parties = parser.spatial_party_fields(words)
        if parties:
            fields.update(parties)
            break
    lines_by_page = [(page['page'], parser._lines(parser.current_document_text(page['raw_text']))) for page in pages]
    final_totals = []
    for number, lines in lines_by_page:
        for _, plain in lines:
            match = _FINAL_SUMMARY.search(plain)
            if match and not _PAGE_SUMMARY.search(plain):
                amount = parser._decimal_money(plain[match.end():].strip(' :;='))
                if amount is not None:
                    final_totals.append((number, amount))
    # Reuse the same label/cell linker as Final on already recognized boxes.
    # PDF reading order may put a right-hand zero on its own text line; this
    # consumes existing source evidence only, with no extra OCR pass.
    for page in pages:
        if not page.get('boxes'):
            continue
        try:
            from tools.ocr_benchmark.layout import TextBox
            from tools.ocr_benchmark.pipeline_v5 import Read
            from tools.ocr_benchmark.pipeline_v4 import lines_of
            from tools.ocr_benchmark.document_fields_v8_final import monetary_observations
            from tools.ocr_benchmark.table_v3 import row_evidence
            boxes = [TextBox(box['text'], tuple(map(tuple, box['polygon'])), box.get('ocr_score'))
                     for box in page['boxes'] if box.get('text') and box.get('polygon')]
            if not boxes:
                continue
            size = (max(point[0] for box in boxes for point in box.polygon),
                    max(point[1] for box in boxes for point in box.polygon))
            read = Read('existing-pdf-source', boxes, [line.ids for line in lines_of(boxes)], size, {})
            for observation in monetary_observations(read):
                if observation['key'] != 'total_amount':
                    continue
                final_totals.append((page['page'], observation['value']))
                findings.append({'code': 'PDF_MONETARY_CELL_LINKED', 'field': 'total_amount',
                                 'page': page['page'], 'value': str(observation['value']),
                                 **row_evidence(boxes, {'label': observation['label_ids'], 'value': observation['ids']})})
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            findings.append({'code': 'PDF_FINANCIAL_LAYOUT_UNAVAILABLE', 'page': page['page'],
                             'error_type': type(exc).__name__, 'requires_review': True})
    summary_page = max((number for number, _ in final_totals), default=total_pages)
    eligible, exclusions = [], []
    for number, lines in lines_by_page:
        for original, plain in lines:
            financial = bool(parser._financial_row_kind(original) or re.match(
                r'^\s*(?:tong\s+(?:cong|tien)|total\b|amount\s+due\b|payable\s+amount\b)', plain))
            if _PAGE_SUMMARY.search(plain) or (financial and number != summary_page):
                exclusions.append({'page': number, 'text': original,
                                   'reason': 'page_or_intermediate_summary'})
                continue
            eligible.append((original, plain))
    fields['total_amount'], fields['vat_rate'] = parser._amount_and_vat(eligible)
    fields['subtotal'], fields['vat_amount'] = parser._financial_amounts(eligible)
    document_totals = {amount for _, amount in final_totals}
    if len(document_totals) == 1:
        supported = next(iter(document_totals))
        if fields['total_amount'] is None:
            fields['total_amount'] = supported
        elif fields['total_amount'] != supported:
            fields['total_amount'] = None
            findings.append({'code': 'PDF_TOTAL_SOURCE_CONFLICT', 'field': 'total_amount',
                             'requires_review': True,
                             'reason': 'Văn bản và ô tổng thanh toán có giá trị khác nhau; giữ bằng chứng, không tự chọn.'})
    if len({amount for _, amount in final_totals}) > 1:
        fields['total_amount'] = None
        findings.append({'code': 'PDF_DOCUMENT_TOTAL_CONFLICT', 'field': 'total_amount',
                         'requires_review': True,
                         'reason': 'Các trang có nhiều tổng thanh toán cuối khác nhau; giữ bằng chứng, không tự chọn một số hoặc cộng chúng lại.'})
    summary = next((page for page in pages if page['page'] == summary_page), None)
    if summary is not None:
        _apply_summary_tax(fields, summary, findings)
    if exclusions:
        findings.append({'code': 'PDF_INTERMEDIATE_TOTALS_EXCLUDED', 'requires_review': True,
                         'reason': 'Giữ tổng tạm/số chuyển trang trong bằng chứng; không cộng hoặc dùng chúng thay tổng cuối hóa đơn.'})
        for field in ('total_amount', 'subtotal', 'vat_amount'):
            if fields[field] is None:
                findings.append({'code': 'PDF_DOCUMENT_SUMMARY_AMBIGUOUS', 'field': field,
                                 'requires_review': True,
                                 'reason': 'Chưa có giá trị tổng cuối hóa đơn đủ rõ; không lấy tổng tạm của trang khác để điền.'})
    return raw, fields, exclusions


def extract_pdf(data, *, include_items=True, page_texts=None):
    """Keep original page numbers and commit each page before reading the next.

    Optional page_texts are OCR text already read by the public legacy helpers;
    the upload path calls this function once with both text and items enabled.
    No cross-page description/cell carry-over is permitted.
    """
    import fitz
    from PIL import Image
    from .invoice_lookup import lookup_url

    pages, items, batches, findings = [], [], [], []
    started = monotonic()
    characters = words_kept = evidence_characters = 0
    batch = None
    used_ocr = False
    stopped = False
    from .tax_identity import recover_tax_regions
    tax_crop_budget = {'remaining':2,'started':monotonic(),'attempts':0}

    def note(code, reason, *, incomplete=True, **details):
        finding = {'code': code, 'reason': reason, 'requires_review': True, **details}
        if incomplete:
            finding['incomplete'] = True
            parser._coverage_finding(code, reason, **details)
        findings.append(finding)

    with fitz.open(stream=data, filetype='pdf') as pdf:
        total = len(pdf)
        if not total:
            raise ValueError('PDF không có trang để trích xuất')
        for index in range(min(total, MAX_DOCUMENT_PAGES)):
            if (monotonic() - started >= MAX_DOCUMENT_SECONDS
                    or characters + (3 if pages else 0) >= MAX_DOCUMENT_CHARACTERS):
                stopped = True
                note('PDF_DOCUMENT_BUDGET_REACHED',
                     f'Dừng sau {len(pages)}/{total} trang do giới hạn thời gian hoặc văn bản; giữ dữ liệu đã xử lý, kết quả chưa đầy đủ.',
                     pages_attempted=len(pages), total_pages=total)
                break
            record = {'page': index + 1, 'raw_text': '', 'boxes': [], 'status': 'failed',
                      'source': 'pdf-text', 'line_numbers': []}
            prepared = None
            page_items, boxes = [], []
            try:
                page = pdf[index]
                try:
                    record['lookup_links'] = [checked['value'] for link in page.get_links()
                                              if isinstance(link.get('uri'), str)
                                              and (checked := lookup_url(link['uri'][:300]))
                                              and checked['open_url']][:12]
                except (ValueError, RuntimeError):
                    record['lookup_links'] = []
                record['size'] = [float(page.rect.width), float(page.rect.height)]
                embedded = page.get_text() or ''
                record['text_complete'] = len(embedded.strip())>40 and not page.get_images()
                if len(embedded.strip()) > 40:
                    text = embedded
                elif page_texts is not None and index < len(page_texts) and page_texts[index].strip():
                    text = page_texts[index]
                    record['source'] = 'pdf-ocr'
                    used_ocr = True
                else:
                    if page.rect.width * page.rect.height * 4 > 30_000_000:
                        raise ValueError('PDF raster exceeds existing 30 MP limit')
                    pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                    with Image.open(io.BytesIO(pixmap.tobytes('png'))) as image:
                        prepared = parser._prepare_image(image)
                    del pixmap
                    record['size'] = [prepared.width, prepared.height]
                    text = parser._ocr_image(prepared)
                    record['source'] = 'pdf-ocr'
                    used_ocr = True
                text = _bounded_text(text, f'pdf_page_{index + 1}')
                remaining = MAX_DOCUMENT_CHARACTERS - characters - (3 if pages else 0)
                if len(text) > remaining:
                    text = text[:max(0, text.rfind('\n', 0, max(0, remaining) + 1))]
                    stopped = True
                    note('PDF_DOCUMENT_TEXT_LIMIT_REACHED',
                         f'Văn bản đạt giới hạn {MAX_DOCUMENT_CHARACTERS} ký tự trên trang {index + 1}; giữ các dòng hoàn chỉnh đã đọc, kết quả chưa đầy đủ.',
                         page=index + 1, text_limit=MAX_DOCUMENT_CHARACTERS)
                record.update(raw_text=text, status='completed')
                if include_items:
                    ruled_table_detected = False
                    ruled_table_columns = None
                    layout_allowed = monotonic() - started < MAX_DOCUMENT_SECONDS
                    if not layout_allowed:
                        stopped = True
                        record['status'] = 'partial'
                        note('PDF_DOCUMENT_TIME_LIMIT_REACHED',
                             f'Đạt ngân sách thời gian tại trang {index + 1}; giữ văn bản đã đọc và chỉ phân tích dòng hàng từ văn bản này.',
                             page=index + 1, time_budget_seconds=MAX_DOCUMENT_SECONDS)
                    try:
                        if not layout_allowed:
                            pass
                        elif record['source'] == 'pdf-text':
                            boxes = [tuple(word[:5]) for word in page.get_text('words', sort=True)]
                            table_words = _item_words(boxes)
                            for name in ('_extract_spatial_table_items', '_extract_staggered_table_items'):
                                reader = getattr(parser, name, None)
                                if reader:
                                    page_items = reader(table_words)
                                    if page_items:
                                        break
                            if not page_items:
                                page_items = _extract_pdf_grid_items(page, len(items))
                            try:
                                ruled_tables = [table for table in page.find_tables().tables
                                                if len(table.rows) >= 2 and len(table.columns) >= 3]
                                ruled_table_detected = bool(ruled_tables)
                                ruled_table_columns = max((len(table.columns) for table in ruled_tables), default=None)
                            except (AttributeError, RuntimeError, ValueError):
                                ruled_table_detected = False
                        else:
                            if prepared is None:
                                if page.rect.width * page.rect.height * 4 > 30_000_000:
                                    raise ValueError('PDF raster exceeds existing 30 MP limit')
                                pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                                with Image.open(io.BytesIO(pixmap.tobytes('png'))) as image:
                                    prepared = parser._prepare_image(image)
                                del pixmap
                                record['size'] = [prepared.width, prepared.height]
                            observed = {}
                            try:
                                reader = getattr(parser, '_image_spatial_items', None)
                                if reader:
                                    page_items = reader(prepared, observed, _item_words)
                            finally:
                                boxes = observed.get('words', [])
                    except (ValueError, RuntimeError, OSError, parser.pytesseract.TesseractError) as exc:
                        record['status'] = 'partial'
                        note('PAGE_ITEM_GEOMETRY_FAILED',
                             f'Không đọc đủ vị trí bảng trang {index + 1}; giữ văn bản và dùng parser văn bản của đúng trang này.',
                             page=index + 1, error_type=type(exc).__name__)
                    if not page_items:
                        page_items = parser._extract_ocr_line_items(_item_text(text))
                    if prepared is not None and boxes:
                        record['tax_crop_candidates'] = recover_tax_regions(
                            prepared,boxes,page=index+1,budget=tax_crop_budget)
                    if not page_items:
                        reader = getattr(parser, 'descriptive_adjustment_items', None)
                        if reader:
                            page_items = reader(text)
                    if not page_items and (ruled_table_detected
                                           or any(_has_item_header(line) for line in text.splitlines())):
                        record['status'] = 'partial'
                        note('PAGE_TABLE_ROWS_UNRESOLVED',
                             f'Trang {index + 1} có tiêu đề bảng nhưng chưa đọc được dòng hàng; không ghép dữ liệu từ trang khác.',
                             page=index + 1)
                    elif (not page_items and pages and pages[-1]['line_numbers'] and text.strip()
                          and not any(_FINAL_SUMMARY.search(parser._plain(line)) for line in text.splitlines())):
                        record['status'] = 'partial'
                        note('PDF_CONTINUATION_ROWS_UNRESOLVED',
                             f'Trang {index + 1} tiếp sau trang có dòng hàng nhưng chưa xác định được bảng tiếp nối; cần đối chiếu trang gốc.',
                             page=index + 1)
            except (ValueError, RuntimeError, OSError, parser.pytesseract.TesseractError) as exc:
                record['status'] = 'partial' if record['raw_text'] else 'failed'
                note('PAGE_OCR_FAILED',
                     f'Không hoàn tất đọc trang {index + 1}; giữ dữ liệu đã đọc và tiếp tục các trang còn lại.',
                     page=index + 1, error_type=type(exc).__name__)
            finally:
                if prepared is not None:
                    prepared.close()

            # Store the page even on failure: later source IDs never shift.
            text_size = len(record['raw_text'])
            batch_cost = text_size + (3 if batch and batch['page_count'] else 0)
            if batch is None or batch['page_count'] >= BATCH_PAGES or batch['characters'] + batch_cost > BATCH_CHARACTERS:
                batch = {'first_page': index + 1, 'last_page': index + 1, 'page_count': 0, 'characters': 0}
                batches.append(batch)
                batch_cost = text_size
            batch.update(last_page=index + 1, page_count=batch['page_count'] + 1,
                         characters=batch['characters'] + batch_cost)
            characters += text_size + (3 if pages else 0)
            capacity = MAX_DOCUMENT_WORDS - words_kept
            if len(boxes) > capacity:
                note('PDF_EVIDENCE_LIMIT_REACHED',
                     'Đạt giới hạn lưu tọa độ OCR; giữ văn bản và các dòng hàng đã nhận diện, bằng chứng vị trí chưa đầy đủ.',
                     page=index + 1, word_limit=MAX_DOCUMENT_WORDS)
            for x0, y0, x1, y1, word in boxes[:capacity]:
                word = str(word)
                if evidence_characters + len(word) > MAX_DOCUMENT_CHARACTERS:
                    note('PDF_EVIDENCE_TEXT_LIMIT_REACHED',
                         'Đạt giới hạn dung lượng văn bản trong tọa độ OCR; dữ liệu đã đọc được giữ lại, bằng chứng vị trí chưa đầy đủ.',
                         page=index + 1, text_limit=MAX_DOCUMENT_CHARACTERS)
                    break
                record['boxes'].append({'text': word, 'polygon': [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]})
                evidence_characters += len(word)
            words_kept += len(record['boxes'])
            for item in page_items:
                if len(items) >= MAX_DOCUMENT_ITEMS:
                    stopped = True
                    note('PDF_ITEM_LIMIT_REACHED',
                         'Đạt giới hạn số dòng hàng; giữ các dòng đã đọc, kết quả chưa đầy đủ.',
                         page=index + 1, item_limit=MAX_DOCUMENT_ITEMS)
                    break
                row = {**item, 'line_no': len(items) + 1, 'page': index + 1}
                record['line_numbers'].append(row['line_no'])
                items.append(row)
            if ruled_table_detected and not page_items:
                note('PDF_TABLE_ROWS_UNRESOLVED',
                     'Phát hiện bảng có đường kẻ nhưng chưa trích xuất được dòng hàng; cần đối chiếu hoặc nhập thủ công.',
                     page=index + 1, detected_columns=ruled_table_columns)
            pages.append(record)
            if stopped:
                break
        if total > MAX_DOCUMENT_PAGES and not stopped:
            stopped = True
            note('DOCUMENT_PAGE_LIMIT_REACHED',
                 f'Chứng từ có {total} trang; giới hạn an toàn là {MAX_DOCUMENT_PAGES} trang. Giữ dữ liệu đã đọc, kết quả chưa đầy đủ.',
                 total_pages=total, pages_processed=len(pages), page_limit=MAX_DOCUMENT_PAGES)

    if not any(page['status'] != 'failed' for page in pages):
        raise RuntimeError('Không đọc được trang PDF nào trong giới hạn xử lý an toàn')
    raw, fields, exclusions = _document_fields(pages, total, findings)
    evidence = {'pages': pages, 'total_pages': total, 'pages_processed': len(pages),
                'pages_completed': sum(page['status'] == 'completed' for page in pages),
                'batches': batches, 'truncated': stopped, 'findings': findings,
                'financial_exclusions': exclusions, 'recognized_fields': fields,
                'recognized_items': items}
    return raw, fields, items, 'pdf-ocr' if used_ocr else 'pdf-text', evidence
