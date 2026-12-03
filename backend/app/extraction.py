"""FINTECH OCR: OCR v5, conservative invoice field extraction and financial checks.

Compatible public functions: money, text_from_file, classify, extract_fields, validate.
OCR output is a *draft* and must be reviewed before approval/tax lookup.
No external AI/API and no changes to the database are performed here.
"""
from __future__ import annotations

import io
import os
import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import date, datetime
from difflib import SequenceMatcher
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlparse

import pytesseract

# Project source may live on D: even when Tesseract executable lives on C:.
_tesseract_cmd = os.environ.get("TESSERACT_CMD", "").strip()
if not _tesseract_cmd and os.name == "nt":
    for _candidate in (
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    ):
        if Path(_candidate).is_file():
            _tesseract_cmd = _candidate
            break
if _tesseract_cmd:
    pytesseract.pytesseract.tesseract_cmd = _tesseract_cmd


def money(raw):
    """Read printed money as Decimal; serialization belongs to the API boundary."""
    if raw is None or str(raw).strip() == "":
        return None
    s = re.sub(r"[^\d,.-]", "", str(raw))
    if not s or s in ("-", ".", ","):
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif s.count(".") > 1:
        s = s.replace(".", "")
    elif s.count(",") > 1:
        s = s.replace(",", "")
    elif "," in s:
        a, b = s.rsplit(",", 1)
        s = (a + b) if len(b) == 3 else (a + "." + b)
    elif "." in s:
        a, b = s.rsplit(".", 1)
        s = (a + b) if len(b) == 3 else s
    try:
        value = Decimal(s)
        if not value.is_finite() or value < 0 or value > Decimal("9999999999999999"):
            return None
        return value
    except (InvalidOperation, ValueError, OverflowError):
        return None


def _plain(s: str) -> str:
    # PyMuPDF can expose visible PDF hyphens as U+00AD soft hyphens; keep the
    # separator recognizable so invoice identifiers such as OCR-2026-001 parse.
    s = unicodedata.normalize("NFKD", s.replace("\u00ad", "-").replace("đ", "d").replace("Đ", "D"))
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def _xml_local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_xml(data: bytes):
    """Parse XML while tolerating a UTF-8 BOM/blank lines before its declaration.

    Some desktop editors prepend a newline before ``<?xml ...?>``. XML requires
    the declaration at byte zero, but trimming only a leading BOM/whitespace is
    safe and keeps the uploaded source bytes untouched on disk.
    """
    normalized = data.removeprefix(b"\xef\xbb\xbf").lstrip(b" \t\r\n")
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", normalized.replace(b"\x00", b""), re.I):
        raise ValueError("XML có DTD/entity không được chấp nhận")
    return ET.fromstring(normalized)


def _xml_has_invoice_structure(root) -> bool:
    """Recognize the HDon/DLHDon e-invoice structure, not the .xml suffix."""
    if _xml_local_tag(root.tag).lower() != "hdon":
        return False
    tags = {_xml_local_tag(node.tag).lower() for node in root.iter()}
    has_header = "dlhdon" in tags and bool(tags & {"shdon", "nlap", "khhdon"})
    has_party = bool(tags & {"nban", "nmua"})
    has_financial_or_lines = bool(tags & {
        "tgtttbso", "tgtcthue", "tgttthue", "dshhdvu", "hhdvu",
    })
    return has_header and has_party and has_financial_or_lines


def _xml_text(data: bytes) -> str:
    # ElementTree does not fetch external entities; reject DTD/ENTITY explicitly.
    root = _parse_xml(data)

    def node_text(parent, tag):
        names = (tag,) if isinstance(tag, str) else tag
        wanted = {name.lower() for name in names}
        for node in parent.iter():
            if _xml_local_tag(node.tag).lower() in wanted and node.text and node.text.strip():
                return node.text.strip()
        return None

    lines = []
    number = node_text(root, "SHDon")
    issued = node_text(root, "NLap")
    total = node_text(root, "TgTTTBSo")
    symbol = node_text(root, "KHHDon")
    # Providers commonly emit both spellings; keep aliases explicit rather
    # than trying to infer subtotal from line items or total arithmetic.
    subtotal = node_text(root, ("TgTCThue", "TgTCTHue"))
    vat_amount = node_text(root, "TgTThue")
    if symbol:
        lines.append("Ký hiệu: " + symbol)
    if number:
        lines.append("Số hóa đơn: " + number)
    if issued:
        lines.append("Ngày: " + issued)
    for seller_node in root.iter():
        if _xml_local_tag(seller_node.tag).lower() == "nban":
            seller_name = node_text(seller_node, "Ten")
            seller_tax = node_text(seller_node, "MST")
            if seller_name:
                lines.append("Đơn vị bán hàng: " + seller_name)
            if seller_tax:
                lines.append("Mã số thuế: " + seller_tax)
            address = node_text(seller_node, "DChi")
            if address:
                lines.append("Địa chỉ: " + address)
            break
    for buyer_node in root.iter():
        if _xml_local_tag(buyer_node.tag).lower() == "nmua":
            buyer_name = node_text(buyer_node, "Ten")
            buyer_tax = node_text(buyer_node, "MST")
            if buyer_name:
                lines.append("Đơn vị mua hàng: " + buyer_name)
            if buyer_tax:
                lines.append("Mã số thuế: " + buyer_tax)
            break
    if subtotal:
        lines.append("Cộng tiền hàng: " + subtotal)
    if vat_amount:
        lines.append("Tiền thuế GTGT: " + vat_amount)
    if total:
        lines.append("Tổng tiền thanh toán: " + total)
    if _xml_has_invoice_structure(root):
        lines.append("Cấu trúc hóa đơn điện tử XML: HDon/DLHDon")
    # Keep other human-readable text for audit/troubleshooting.
    content = " ".join(t.strip() for t in root.itertext() if t and t.strip())
    return ("\n".join(lines) + "\n" + content)[:60000]


def _ocr_table_cells(line: str) -> list[str] | None:
    if "|" in line:
        return [cell.strip() for cell in line.split("|")]
    if "\t" in line:
        return [cell.strip() for cell in line.split("\t")]
    return None


def extract_xml_fields(data):
    """Read the invoice structure directly; no flattened party/tax guessing."""
    root = _parse_xml(data)
    def child(parent, tag):
        return next((n for n in list(parent) if _xml_local_tag(n.tag).lower()==tag.lower()), None) if parent is not None else None
    def value(parent, tag):
        node = child(parent,tag)
        return node.text.strip() if node is not None and node.text and node.text.strip() else None
    document = root if _xml_local_tag(root.tag).lower()=='dlhdon' else next(
        (n for n in root.iter() if _xml_local_tag(n.tag).lower()=='dlhdon'), None)
    fields = {key:None for key in ('invoice_number','invoice_symbol','invoice_date','seller_name',
        'seller_tax_code','buyer_name','buyer_tax_code','subtotal','vat_amount','vat_rate','total_amount','qr_url','currency')}
    fields.update(document_type='einvoice' if document is not None else 'unknown', confidence_score=None)
    if document is None:
        return fields
    common, content = child(document,'TTChung'), child(document,'NDHDon')
    fields['invoice_number'],fields['invoice_symbol'] = value(common,'SHDon'),value(common,'KHHDon')
    issued = value(common,'NLap')
    try: fields['invoice_date'] = date.fromisoformat(issued[:10]) if issued else None
    except ValueError: pass
    fields['currency'] = value(common,'DVTTe')
    if fields['currency'] is None:
        fields.pop('currency')  # Absence must not overwrite the existing DB default.
    for role,tag in (('seller','NBan'),('buyer','NMua')):
        party = child(content,tag)
        fields[role+'_name'],fields[role+'_tax_code'] = value(party,'Ten'),value(party,'MST')
    payment = child(content,'TToan')
    if payment is None:payment=child(document,'TToan')
    if payment is None:
        candidates=[node for node in document.iter() if _xml_local_tag(node.tag).lower()=='ttoan']
        if len(candidates)==1:payment=candidates[0]
    for key,tag in (('subtotal','TgTCThue'),('vat_amount','TgTThue'),('total_amount','TgTTTBSo')):
        fields[key] = _xml_decimal(value(payment,tag),key)
    return fields


def _line_item_header(cells: list[str]) -> dict[str, int] | None:
    labels = [_plain(cell).strip(" :#.;") for cell in cells]

    def find_index(terms: tuple[str, ...]) -> int | None:
        return next((i for i, label in enumerate(labels) if any(term in label for term in terms)), None)

    description = find_index(("ten hang hoa", "ten hang", "dien giai", "description", "item name", "product"))
    amount = find_index(("thanh tien", "line total", "amount"))
    if description is None or amount is None or description == amount:
        return None
    return {
        "description": description,
        "amount": amount,
        "unit": find_index(("don vi tinh", "dvt", "unit of measure", "unit")),
        "quantity": find_index(("so luong", "quantity", "qty", "sl")),
        "unit_price": find_index(("don gia", "unit price", "price")),
    }


def _is_summary_or_party_line(text: str) -> bool:
    plain = _plain(text)
    return bool(re.search(
        r"\b(?:subtotal|grand total|total amount|amount due|cong tien hang|tong tien|tong cong|"
        r"tien thue|thue suat|vat amount|tax amount|ma so thue|seller|supplier|buyer|"
        r"don vi ban hang|ten don vi|chiet khau|discount|ghi chu|note|cam on|thank you|ky ten|signature|hinh thuc thanh toan)\b",
        plain,
    ))


def _ocr_numeric_cell(value: str | None) -> Decimal | None:
    if value is None or not value.strip():
        return None
    return money(value)


def _extract_ocr_line_items(raw_text: str | None) -> list[dict]:
    """Parse only explicitly delimited OCR table rows with a visible amount.

    A recognized table header maps quantity/unit-price columns. Without that
    header, only the unambiguous `row number | description | amount` shape is
    accepted. Free-form OCR text is never treated as a product row.
    """
    if not raw_text:
        return []
    header = None
    result = []
    seen: set[tuple] = set()
    for line in raw_text.splitlines():
        cells = _ocr_table_cells(line)
        if not cells:
            continue
        detected = _line_item_header(cells)
        if detected:
            header = detected
            continue
        if len(cells) < 3 or not re.fullmatch(r"\s*\d{1,3}[.)]?\s*", cells[0]):
            continue
        row_no = int(re.sub(r"\D", "", cells[0]))
        if row_no < 1 or _is_summary_or_party_line(" ".join(cells)):
            continue

        if header is None:
            # This shape exposes a description and a final amount only; do not
            # guess whether any intermediate numeric value is quantity/price.
            if len(cells) != 3:
                continue
            description_index, amount_index = 1, 2
            unit_index = quantity_index = unit_price_index = None
        else:
            description_index = header["description"]
            amount_index = header["amount"]
            unit_index = header["unit"]
            quantity_index = header["quantity"]
            unit_price_index = header["unit_price"]
            if max(description_index, amount_index) >= len(cells):
                continue

        description = " ".join(cells[description_index].split()).strip(" \t:;.,")
        amount = _ocr_numeric_cell(cells[amount_index])
        if not description or amount is None:
            continue
        if re.match(r'^(?:chiet khau|discount|tong cong|subtotal|ghi chu|note)\b',_plain(description)):
            continue  # Adjustment/notes stay in the original audit evidence.
        if len(description) > 2000:
            continue
        unit = cells[unit_index].strip()[:30] or None if unit_index is not None and unit_index < len(cells) else None
        quantity = _ocr_numeric_cell(cells[quantity_index]) if quantity_index is not None and quantity_index < len(cells) else None
        unit_price = _ocr_numeric_cell(cells[unit_price_index]) if unit_price_index is not None and unit_price_index < len(cells) else None
        key = (row_no, description, unit, quantity, unit_price, amount)
        if key in seen:
            continue
        seen.add(key)
        result.append({
            "line_no": len(result) + 1,
            "description": description,
            "unit": unit,
            "quantity": quantity,
            "unit_price": unit_price,
            "amount": Decimal(str(amount)),
        })
    if not result and classify('png',raw_text) == 'bill':
        active = False
        for line in raw_text.splitlines():
            plain = _plain(line)
            if re.search(r'\b(?:ngay|date)\b',plain):
                active = True
                continue
            if _is_summary_or_party_line(line) or re.match(r'^(?:tien khach|tien thua|giam|discount|ghi chu|note)',plain):
                active = False
            match = re.fullmatch(r'(.+?)\s+(\d+(?:[.,]\d+)*)',line.strip())
            if active and match and re.search(r'[a-z]',_plain(match[1])):
                amount = _decimal_money(match[2])
                if amount is not None and not re.search(r'[:()]',match[1]):
                    result.append({'line_no':len(result)+1,'description':match[1].strip(),
                        'unit':None,'quantity':None,'unit_price':None,'amount':amount})
    return result


def _ocr_item_table_fragment(raw_text: str) -> str:
    """Keep only a clearly headed item table from a secondary OCR layout pass."""
    lines = raw_text.splitlines()
    for index, line in enumerate(lines):
        cells = _ocr_table_cells(line)
        if not cells or not _line_item_header(cells):
            continue
        fragment = [line]
        for candidate in lines[index + 1:]:
            if not candidate.strip():
                continue
            row_cells = _ocr_table_cells(candidate)
            if row_cells and re.fullmatch(r"\s*\d{1,3}[.)]?\s*", row_cells[0]):
                fragment.append(candidate)
                continue
            if _is_summary_or_party_line(candidate):
                break
            # A wrapped continuation cannot be mapped to table columns safely.
            break
        return "\n".join(fragment)
    return ""


def extract_line_items(data: bytes, ext: str, raw_text: str | None = None) -> list[dict]:
    """Extract XML rows or conservative, explicitly delimited OCR table rows.

    XML continues to use the confirmed HDon/DLHDon/NDHDon/DSHHDVu/HHDVu
    mapping. Raster/PDF text must include a delimited table header (or the
    narrow 3-cell row shape) and an explicit amount; missing values stay None.
    """
    extension = ext.lower().lstrip(".")
    if extension in ("jpg", "jpeg", "png", "pdf"):
        if re.search(r'<eInvoice\s*>',raw_text or '',re.I):
            result=[]
            for block in re.findall(r'<Item\s*>(.*?)</Item\s*>',raw_text,re.I|re.S):
                def tag(name):
                    matches=set(re.findall(r'<'+name+r'\s*>([^<>\n]+)</'+name+r'\s*>',block,re.I))
                    return next(iter(matches)).strip() if len(matches)==1 else None
                description=tag('ItemName');amount=_decimal_money(tag('Amount'))
                if description and amount is not None:
                    result.append({'line_no':len(result)+1,'description':description,'unit':tag('Unit'),
                        'quantity':_spatial_quantity(tag('Quantity') or ''),'unit_price':_decimal_money(tag('UnitPrice')),'amount':amount})
            if result:return result
        return _extract_ocr_line_items(raw_text)
    if extension != "xml":
        return []
    root = _parse_xml(data)

    def local_tag(tag):
        return _xml_local_tag(tag)

    def child_text(parent, tag):
        # Direct children keep similarly named header and nested tax fields
        # from being mistaken for line-item values.
        for node in list(parent):
            if local_tag(node.tag).lower() == tag.lower() and node.text and node.text.strip():
                return node.text.strip()
        return None

    result = []
    for detail in root.iter():
        if local_tag(detail.tag).lower() != "hhdvu":
            continue
        description = child_text(detail, "THHDVu")
        raw_amount = child_text(detail, "ThTien")
        amount = _xml_decimal(raw_amount, 'amount')
        # A row without both identifying text and an explicit amount is not a
        # valid persisted invoice item; never synthesize a line from totals.
        if not description or amount is None:
            continue
        if re.match(r'^(?:chiet khau|discount|tong cong|subtotal|ghi chu|note)\b',_plain(description)):
            continue
        result.append({
            "line_no": len(result) + 1,
            "description": description[:2000],
            "unit": child_text(detail, "DVTinh"),
            "quantity": _xml_decimal(child_text(detail, "SLuong"), 'quantity', quantity=True),
            "unit_price": _xml_decimal(child_text(detail, "DGia"), 'unit_price'),
            "amount": Decimal(str(amount)),
        })
        for key,tag in (('vat_rate','TSuat'),('vat_amount','TThue')):
            literal = child_text(detail,tag)
            if literal is not None:
                result[-1][key] = _xml_decimal(literal.rstrip('%'),key)
    return result


def _prepare_image(image):
    from PIL import Image, ImageOps
    if image.info.get('fintech_prepared'):
        return image.copy()
    from .ocr_preprocessing import preprocess
    image, _ = preprocess(image)
    image.load()
    if image.width * image.height > 30_000_000:
        raise ValueError("Ảnh quá lớn để xử lý OCR (trên 30 MP)")
    # Small screenshots/scans (e.g., 556 x 551) are hard to read at native size.
    # Enlarge but cap pixel count to avoid large memory allocations.
    shortest = min(image.size)
    scale = min(3.0, max(1.0, 1600 / max(1, shortest)))
    if scale > 1.05 and image.width * image.height * scale * scale <= 24_000_000:
        image = image.resize(
            (round(image.width * scale), round(image.height * scale)),
            Image.Resampling.LANCZOS,
        )
    image.info['fintech_prepared'] = True
    return image


def _amount_from_total_row_ocr(fragment: str) -> int | None:
    """Interpret digits seen inside a cropped TOTAL row, not generic page text.

    Thousands separators may be dot/comma; mixed separators are accepted only
    when groups have exactly three digits. This avoids confusing a VAT amount
    with a computed total and never fills a number from words alone.
    """
    candidates = re.findall(
        r"(?<![0-9])(?:[0-9]{1,3}(?:[.,][0-9]{3}){1,4}|[0-9]{4,12})(?![0-9])",
        fragment,
    )
    numbers = []
    for candidate in candidates:
        digits = re.sub(r"[.,]", "", candidate)
        if digits.isdigit():
            value = int(digits)
            if 0 < value <= 9_999_999_999_999:
                numbers.append(value)
    # A crop with multiple plausible values is ambiguous; don't guess.
    return numbers[0] if len(set(numbers)) == 1 else None


def _recover_total_from_image(image) -> int | None:
    """Conservatively recover a total from a spatially labelled invoice row.

    Procedure: locate a near-match to the 'total payment' label using Tesseract
    boxes, OCR two overlapping numeric regions on the SAME line, then require
    both regions to agree. No amount is synthesized by VAT arithmetic.
    """
    from PIL import Image, ImageOps

    try:
        data = pytesseract.image_to_data(
            image,
            lang="vie+eng",
            config="--psm 11",
            output_type=pytesseract.Output.DICT,
            timeout=35,
        )
    except (pytesseract.TesseractError, RuntimeError):
        return None  # Best effort; standard fields remain available.

    groups = {}
    for index, word in enumerate(data.get("text", [])):
        if not word or not word.strip():
            continue
        group = (data["block_num"][index], data["par_num"][index], data["line_num"][index])
        groups.setdefault(group, []).append(index)

    target_labels = (
        "tong tien thanh toan", "tong cong thanh toan", "tong thanh toan",
        "tong tien phai thanh toan", "grand total", "total amount", "amount due",
    )
    for group in groups.values():
        label = _plain(" ".join(data["text"][i] for i in group))
        # Reject other rows such as 'tiền thuế GTGT' and 'hình thức thanh toán'.
        if not ("toan" in label or "total" in label or "amount due" in label):
            continue
        similarity = max(SequenceMatcher(None, label.strip(" :;.,"), target).ratio()
                         for target in target_labels)
        if similarity < 0.77:
            continue

        top = min(int(data["top"][i]) for i in group)
        bottom = max(int(data["top"][i]) + int(data["height"][i]) for i in group)
        height = max(9, bottom - top)
        # No columns -> never OCR any arbitrary number from the page.
        right = int(image.width * 0.95)
        values = []
        for left_fraction in (0.65, 0.82):
            left = int(image.width * left_fraction)
            y0 = max(0, int(top - height * 0.35))
            y1 = min(image.height, int(top + height * 1.15))
            if right <= left or y1 <= y0:
                continue
            crop = ImageOps.autocontrast(image.crop((left, y0, right, y1)).convert("L"))
            # Upscale tiny line crops; keep dimensions capped.
            if crop.width * crop.height < 2_000_000:
                crop = crop.resize((crop.width * 2, crop.height * 2), Image.Resampling.LANCZOS)
            try:
                result = pytesseract.image_to_string(
                    crop,
                    lang="eng",
                    config="--psm 11 -c tessedit_char_whitelist=0123456789.,",
                    timeout=12,
                )
            except (pytesseract.TesseractError, RuntimeError):
                continue
            found = _amount_from_total_row_ocr(result)
            if found is not None:
                values.append(found)
        # Require the two different crop widths to support the SAME amount.
        if len(values) == 2 and values[0] == values[1]:
            return values[0]
    return None





def _money_from_numeric_crop(raw: str) -> int | None:
    """A single amount from a right-hand invoice cell, never a nearby date/code.

    Crop must already be anchored to a labelled financial row. Mixed thousand
    separators are tolerated because Tesseract often confuses dots and commas.
    """
    candidates = re.findall(
        r"(?<![\d])(?:\d{1,3}(?:[.,]\d{3}){1,4}|\d{4,12})(?![\d])",
        raw or "",
    )
    parsed = {int(re.sub(r"[.,]", "", candidate)) for candidate in candidates}
    if len(parsed) != 1:
        return None
    value = next(iter(parsed))
    return value if 0 < value <= 9_999_999_999_999 else None


def _financial_row_kind(label: str) -> str | None:
    """Identify labels; don't assume all Vietnamese invoices share a layout."""
    s = re.sub(r"[^a-z0-9 ]", " ", _plain(label))
    s = " ".join(s.split())
    if re.search(r'tong (?:cong )?(?:tien )?(?:phai )?thanh toan',s) or any(t in s for t in ("grand total", "total amount")):
        return "total_amount"
    if any(t in s for t in ("thue suat", "vat rate", "so tien viet bang", "bang chu")):
        return None
    if any(t in s for t in ("tien thue gtgt", "tien thue vat", "vat amount", "tax amount", "tong tien thue")):
        return "vat_amount"
    if any(t in s for t in ("cong tien hang", "tong tien hang", "tien hang truoc thue", "tien truoc thue", "subtotal")):
        return "subtotal"
    # Minor accented OCR mistakes, e.g. 'Công tiễn hing' in the test image.
    for kind, known in (
        ("subtotal", ("cong tien hang", "tong tien hang")),
        ("vat_amount", ("tien thue gtgt",)),
    ):
        if max(SequenceMatcher(None, s, t).ratio() for t in known) >= 0.77:
            return kind
    return None


def _recover_financial_rows_from_image(image, missing: set[str]) -> dict[str, int]:
    """Recover subtotal and VAT from spatially aligned labelled table rows.

    Uses page OCR word coordinates and a *right-side* column, then independently
    reads 3 small crop variants. Requires >=2 matching readings; ambiguous rows
    stay empty. No financial value is inferred from arithmetic alone.
    """
    if not missing:
        return {}
    from PIL import ImageOps
    try:
        data = pytesseract.image_to_data(
            image, lang="vie+eng", config="--psm 11",
            output_type=pytesseract.Output.DICT, timeout=35,
        )
    except (pytesseract.TesseractError, RuntimeError):
        return {}
    groups = {}
    for idx, word in enumerate(data.get("text", [])):
        if not word or not word.strip():
            continue
        key = (data["block_num"][idx], data["par_num"][idx], data["line_num"][idx])
        groups.setdefault(key, []).append(idx)

    findings: dict[str, set[int]] = {}
    for indices in groups.values():
        words = [data["text"][i] for i in indices]
        kind = _financial_row_kind(" ".join(words))
        if kind not in missing:
            continue
        top = min(int(data["top"][i]) for i in indices)
        bottom = max(int(data["top"][i]) + int(data["height"][i]) for i in indices)
        right_of_label = max(int(data["left"][i]) + int(data["width"][i]) for i in indices)
        # This method applies only when labelled totals are in a left-hand
        # column and the values occupy a separate column to the right.
        if right_of_label >= image.width * 0.78:
            continue
        y0, y1 = max(0, top - 5), min(image.height, bottom + 11)
        if y1 - y0 < 12:
            continue
        readings = []
        for left_frac, threshold, psm in ((.84, None, 11), (.84, 160, 7), (.86, 160, 11)):
            x0, x1 = max(int(image.width * left_frac), right_of_label + 12), int(image.width * .935)
            if x1 <= x0 + 30:
                continue
            patch = ImageOps.autocontrast(image.crop((x0, y0, x1, y1)).convert("L"))
            if threshold is not None:
                patch = patch.point(lambda value: 255 if value > threshold else 0)
            try:
                raw_amount = pytesseract.image_to_string(
                    patch, lang="eng",
                    config=f"--psm {psm} -c tessedit_char_whitelist=0123456789.,",
                    timeout=8,
                )
            except (pytesseract.TesseractError, RuntimeError):
                continue
            value = _money_from_numeric_crop(raw_amount)
            if value is not None:
                readings.append(value)
        if readings:
            from collections import Counter
            counter = Counter(readings)
            value, count = counter.most_common(1)[0]
            if count >= 2 and count > sum(n for other, n in counter.items() if other != value):
                findings.setdefault(kind, set()).add(value)
    # A financial label repeated with different accepted amounts is ambiguous.
    return {kind: next(iter(values)) for kind, values in findings.items() if len(values) == 1}


def _consistent_recovered_amounts(existing: dict, recovered: dict[str, int]) -> dict[str, int]:
    """Avoid populating OCR numbers that contradict an already read total.

    Do not manufacture a missing VAT/subtotal using a formula. Arithmetic may
    reject contradictory reads but must never be a source of OCR values.
    """
    selected = {k: v for k, v in recovered.items() if existing.get(k) is None}
    if not selected:
        return {}
    total = existing.get("total_amount")
    subtotal = selected.get("subtotal", existing.get("subtotal"))
    vat = selected.get("vat_amount", existing.get("vat_amount"))
    if total is not None and subtotal is not None and vat is not None:
        if abs(Decimal(str(subtotal)) + Decimal(str(vat)) - Decimal(str(total))) >= Decimal("2"):
            return {}
    return selected


def _ocr_image(image) -> str:
    image = _prepare_image(image)
    # PSM 11 works well on invoices with mixed column layouts and small labels.
    try:
        text = pytesseract.image_to_string(image, lang="vie+eng", config="--psm 11", timeout=35)
    except pytesseract.TesseractNotFoundError as exc:
        raise RuntimeError("Tesseract OCR engine is unavailable") from exc
    # Use a second page-layout pass only if the first pass did not identify core fields.
    extracted = extract_fields(text, "png")
    core_count = sum(bool(extracted.get(k)) for k in (
        "invoice_number", "invoice_date", "seller_name", "seller_tax_code"
    ))
    if core_count < 3:
        alternative = pytesseract.image_to_string(image, lang="vie+eng", config="--psm 6", timeout=35)
        other = extract_fields(alternative, "png")
        other_count = sum(bool(other.get(k)) for k in (
            "invoice_number", "invoice_date", "seller_name", "seller_tax_code"
        ))
        if other_count > core_count:
            text = alternative
        elif other_count == core_count and len(alternative.strip()) > len(text.strip()) * 1.3:
            text = alternative
    # In many Vietnamese invoice templates the issued date sits above the
    # seller block; cropping that header reduces interference from the table.
    if extract_fields(text, "png")["invoice_date"] is None and image.height >= 500:
        header = image.crop((
            int(image.width * 0.25), int(image.height * 0.07),
            image.width, int(image.height * 0.23),
        ))
        header_text = pytesseract.image_to_string(
            header, lang="vie+eng", config="--psm 6", timeout=25
        )
        if _get_date(_lines(header_text)) is not None:
            text = header_text + "\n" + text
    # A targeted lower-page pass helps to recover VAT/total labels embedded
    # inside dense tabular invoice sections; never invent financial numbers.
    fields = extract_fields(text, "png")
    if (fields["total_amount"] is None or fields["vat_rate"] is None) and \
            fields["document_type"] == "einvoice" and image.height >= 500:
        bottom = image.crop((0, int(image.height * 0.46), image.width, int(image.height * 0.79)))
        bottom_text = pytesseract.image_to_string(
            bottom, lang="vie+eng", config="--psm 6", timeout=25
        )
        # Keep only content relevant to the invoice for the extra OCR pass.
        if re.search(r"(?:thue|tong|suat|thanh toan|total)", _plain(bottom_text)):
            text += "\n" + bottom_text
    # When the table is unreadable in a full-page pass, only recover a
    # TOTAL value if a labelled row is found and two crops agree.
    if extract_fields(text, "png")["total_amount"] is None:
        recovered_total = _recover_total_from_image(image)
        if recovered_total is not None:
            text += f"\nTổng tiền thanh toán: {recovered_total:,}".replace(",", ".")
    fields = extract_fields(text, "png")
    missing = {k for k in ("subtotal", "vat_amount") if fields[k] is None}
    if missing and fields["document_type"] == "einvoice":
        amounts = _recover_financial_rows_from_image(image, missing)
        amounts = _consistent_recovered_amounts(fields, amounts)
        labels = {"subtotal": "Cộng tiền hàng", "vat_amount": "Tiền thuế GTGT"}
        for key, value in amounts.items():
            # Append labelled OCR evidence for the existing extract_fields parser.
            text += f"\n{labels[key]}: {value}"
    # Sparse PSM 11 can split a dense multi-row table into disconnected blocks.
    # Retry only when a recognizable table header exists but no safe line row
    # was parsed; append only the alternative table fragment, never its totals.
    has_item_header = any(
        (cells := _ocr_table_cells(line)) and _line_item_header(cells)
        for line in text.splitlines()
    )
    if has_item_header and not _extract_ocr_line_items(text):
        try:
            table_pass = pytesseract.image_to_string(
                image, lang="vie+eng", config="--psm 6", timeout=35
            )
        except (pytesseract.TesseractError, RuntimeError):
            table_pass = ""
        fragment = _ocr_item_table_fragment(table_pass) if table_pass else ""
        if fragment and _extract_ocr_line_items(fragment):
            text += "\n" + fragment
    return text[:60000]


def text_from_file(data: bytes, ext: str) -> tuple[str, str]:
    """Return (raw_text, method); raise on OCR failure instead of silently returning ''."""
    ext = ext.lower().lstrip(".")
    if ext == "jpeg":
        ext = "jpg"
    if ext == "xml":
        return _xml_text(data), "xml"
    if ext == "pdf":
        import fitz
        from PIL import Image
        with fitz.open(stream=data, filetype="pdf") as pdf:
            pages = list(pdf)[:12]
            text = "\n".join(page.get_text() for page in pages)
            if len(text.strip()) > 40:
                return text[:60000], "pdf-text"
            ocr_pages = []
            for page in pages[:3]:
                pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                img = Image.open(io.BytesIO(pix.tobytes("png")))
                ocr_pages.append(_ocr_image(img))
            return "\n".join(ocr_pages)[:60000], "pdf-ocr"
    if ext in ("jpg", "png"):
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            return _ocr_image(image), "image-ocr"
    raise ValueError("Định dạng không được hỗ trợ: " + ext)


def classify(ext: str, text: str) -> str:
    low = _plain(text)
    extension = ext.lower().lstrip(".")
    if extension == "xml":
        return "einvoice" if "cau truc hoa don dien tu xml" in low else "unknown"
    if any(x in low for x in (
        "hoa don gia tri gia tang", "hoa don dien tu", "vat invoice"
    )):
        return "einvoice"
    if any(x in low for x in ("hoa don ban le", "bill", "receipt", "phieu thu")):
        return "bill"
    if re.search(r'(?m)^\s*(?:phieu thanh toan|hoa don ban hang)\s*(?:$|[:#])',low):
        return "bill"
    return "unknown"


def _lines(raw: str):
    # Keep original and accent-insensitive forms side by side.
    lines = [" ".join(line.split()) for line in raw.splitlines() if line.strip()]
    return [(s, _plain(s)) for s in lines]


_VIETNAMESE_DATE_VALUE = r'(\d{1,2})\s+thang(?:\s*\(month\))?\s+(\d{1,2})\s+nam(?:\s*\(year\))?\s+(\d{4})'


def _get_date(lines) -> date | None:
    # Prefer the heading date over "Ngày chuyển đổi" / signing dates below tables.
    for original, plain in lines:
        if re.search(r'chuyen doi|ky ngay|thanh toan|han thanh toan|due date|payment date|dieu chinh cho|thay the cho|hoa don goc', plain):
            continue
        if not re.search(r"\b(?:ngay|x?gay|date|issued)\b", plain):
            continue
        m = re.search(r"\b(?:ngay|x?gay|date|issued)\s*[:;,.-]?\s*(\d{1,2})\s*(?:thang)\s*(\d{1,2})\s*(?:nam|nm|ndm)\s*(\d{4})\b", plain)
        if m:
            try:
                return date(int(m[3]), int(m[2]), int(m[1]))
            except ValueError:
                continue
        m = re.search(r"\b(?:ngay|x?gay|date|issued)(?:\s+lap)?\s*[:;,.-]?\s*(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b", plain)
        if m:
            try:
                return date(int(m[3]), int(m[2]), int(m[1]))
            except ValueError:
                continue
        m = re.search(r"\b(?:ngay|x?gay|date|issued)(?:\s+lap)?\s*[:;,.-]?\s*(\d{4})-(\d{2})-(\d{2})\b", plain)
        if m:
            try:
                return date(int(m[1]), int(m[2]), int(m[3]))
            except ValueError:
                continue
    return None


def _invoice_number(lines) -> str | None:
    for original, plain in lines:
        # Explicit invoice numbers take precedence over "Mẫu số"/"Ký hiệu".
        for pattern in (
            r"(?:^|\s)(?:so\s+hoa\s+don|so\s+hdon|so\s+bill|receipt\s*(?:no\.?|number)|invoice\s*(?:no\.?|number))\s*[:;.#]?\s*([a-z0-9/-]{4,32})\b",
            r"(?:^|\s)so\s*[:;.]\s*([0-9oOilI]{4,16})\b",
        ):
            m = re.search(pattern, plain)
            if m:
                candidate = m[1].upper()
                # Convert OCR O/I/L only for wholly numeric-looking invoice numbers.
                if re.fullmatch(r"[0-9OIL]{4,16}", candidate):
                    candidate = candidate.translate(str.maketrans({"O": "0", "I": "1", "L": "1"}))
                if any(ch.isdigit() for ch in candidate) and 4 <= len(candidate) <= 32:
                    return candidate
    return None


def _party_fields(lines):
    """Associate labels within party regions; never use the first MST by default.

    Explicit same-line seller/buyer labels split regions before tax matching.
    Unlabelled tax codes are usable only inside an identified party region.
    """
    from .invoice_financials import party_value_kind
    result = {'seller_name': None, 'seller_tax_code': None,
              'buyer_name': None, 'buyer_tax_code': None}
    active = None
    pending_name = False
    values = {key: set() for key in result}
    company_names={'seller':set(),'buyer':set()}
    seller_label = r'(?:(?:don|dxm)\s*v[ij]\s*ban\s*hang|nguoi ban(?: hang)?|nha cung cap|cua hang(?=\s*[:;]|$)|seller(?: name)?|supplier)'
    buyer_label = r'(?:ten don vi mua hang|don\s*v[ij]\s*mua\s*hang|(?:ten |ho ten )?nguoi mua(?: hang)?|buyer(?: name| company)?)'
    role_re = re.compile(r'\b(' + seller_label + '|' + buyer_label + r')\s*[:;]?', re.I)
    def name_ok(text):
        plain = _plain(text)
        return (len(text.strip()) >= 3 and plain.strip() not in ('hang','bang','ban','mua','nguoi','ten','bảng','bằng') and bool(re.search(r'[a-z]', plain)) and not re.search(r'[()]',text)
                and party_value_kind(text) in (None, 'name_candidate')
                and not re.search(r'\b(?:ngay|date|mst|m s t|ma so thue|tax code|tax id|dia chi|address|ngan hang|bank|hoa don|invoice|phieu thanh toan|receipt|payment|ghi chu|note|tong|total|so bill)\b', plain))
    for original, plain in lines:
        # Signatures delimit party data; they are never name labels.
        if (re.fullmatch(r'[. |]*(?:nguoi (?:ban|mua)(?: hang)?\s*){1,2}[. |]*',plain)
                or re.match(r'^[. |]*nguoi (?:ban|mua)\b',plain) and ':' not in plain and not re.search(r'cong ty|company|khach',plain)):
            active,pending_name=None,False
            continue
        if re.search(r'^(?:stt|description|ten hang|cong tien|subtotal|tong tien|total|so tien bang chu)\b', plain):
            active, pending_name = None, False
        labels = [] if re.match(r'^(?:tax code|ma so thue|mst|buyer tax code)\b',plain) else [
            label for label in role_re.finditer(plain)
            if label.start()==0 or ':' in label[0] or ';' in label[0]]
        segments = []
        if labels:
            for i, label in enumerate(labels):
                active = 'buyer' if re.fullmatch(buyer_label, label[1]) else 'seller'
                end = labels[i+1].start() if i+1 < len(labels) else len(original)
                segments.append((active, original[label.end():end].strip(' :;'), True))
        else:
            segments.append((active, original, False))
        for role, segment, labelled in segments:
            folded = _plain(segment)
            # An isolated "Ten don vi" belongs to the current labelled region.
            candidate = re.sub(r'^(?:ten don vi|company name)\s*[:;]\s*', '', segment, flags=re.I)
            if _plain(segment).startswith('ten don vi:'):
                candidate = segment.split(':', 1)[1].strip()
            if role and name_ok(candidate) and (labelled or pending_name or re.match(r'^(?:ten don vi|company name)', _plain(segment))):
                values[role+'_name'].add(candidate.strip())
                if re.match(r'^(?:ten don vi|company name)\s*[:;]',_plain(segment)):
                    company_names[role].add(candidate.strip())
                pending_name = False
            elif labelled:
                pending_name = not segment.strip()
    for key, candidates in values.items():
        role=key.split('_')[0]
        if key.endswith('_name') and len(company_names[role])==1:
            result[key]=next(iter(company_names[role]));continue
        if len(candidates) == 1:
            result[key] = next(iter(candidates))
    # Retail seller names may be unlabelled, but only in a short document header.
    # Reject headings, labels, financial text and notes through the same gate.
    if not result['seller_name'] and any(re.search(r'hoa don|invoice|phieu thanh toan|receipt',p) for _,p in lines[:12]):
        header = []
        for original, plain in lines[:12]:
            if re.search(r'\b(?:ngay|date|so bill|so hoa don|invoice no|ma so thue|tax code|buyer)\b', plain):
                break
            if name_ok(original) and not re.search(r'[:()]|\d', original) and not plain.startswith(('mau test','mau kiem thu')):
                header.append(original)
        companies=[name for name in header if re.match(r'^(?:cong ty|cty|company|corporation)\b',_plain(name))]
        if len(companies)==1:result['seller_name']=companies[0]
        elif len(header) == 1:result['seller_name'] = header[0]
    # One identifier parser for text, layout, upload and chat. Legacy name
    # heuristics cannot choose or overwrite a taxpayer number.
    from .tax_identity import tax_identity
    identity = tax_identity('\n'.join(original for original,_ in lines))
    for role in ('seller','buyer'):
        result[role+'_tax_code'] = identity['roles'][role]['value']
    return result


def _seller_and_tax(lines):
    fields = _party_fields(lines)
    return fields['seller_name'], fields['seller_tax_code']


def _amount_and_vat(lines) -> tuple[Decimal | None, Decimal | None]:
    total = None
    vat = None
    for _original, plain in _linked_amount_lines(lines):
        if vat is None:
            m = re.search(r"\b(?:thue\s+suat(?:\s+gtgt)?|vat\s*rate)\s*[:;]?\s*(\d{1,2}(?:[.,]\d+)?)\s*%", plain)
            if m:
                try:
                    v = Decimal(m[1].replace(",", "."))
                    if 0 <= v <= 30:
                        vat = v
                except ValueError:
                    pass
        if total is not None:
            continue
        m = re.search(
            r"\b(?:tong\s+(?:cong\s+)?(?:tien\s+)?(?:phai\s+)?thanh\s+toan|tong\s+cong(?:\s+tien)?|total\s+amount|amount\s+due|grand\s+total|total)\s*[:;]?\s*([0-9][0-9.,]{0,20})\b",
            plain,
        )
        if m:
            total = money(m[1])
    return total, vat


def _linked_amount_lines(lines):
    """Join a financial label to the immediately following numeric-only line."""
    result = []
    for i,(original,plain) in enumerate(lines):
        if i+1<len(lines) and (_financial_row_kind(original) or re.search(r'thue\s+suat|vat\s*rate',plain)):
            following = lines[i+1][0]
            if (_decimal_money(following) is not None or
                    re.search(r'thue\s+suat|vat\s*rate',plain) and re.fullmatch(r'\d{1,2}(?:[.,]\d+)?\s*%',following)):
                original += ' '+following
                plain = _plain(original)
        result.append((original,plain))
    return result



def _invoice_symbol(lines) -> str | None:
    """Use only an explicit invoice-symbol label, never the template-model number."""
    for _original, plain in lines[:35]:
        match = re.search(
            r"\b(?:ky\s+hieu(?:\s+hoa\s+don)?|invoice\s+symbol)\s*[:;.]?\s*([a-z0-9][a-z0-9/-]{2,24})\b",
            plain,
        )
        if match:
            candidate = match[1].upper()
            if candidate not in ("HOA", "DON", "MAU") and any(x.isdigit() for x in candidate):
                return candidate
    return None


_HEADER_LABELS = {
    'invoice_number': (r'(?:so(?: hoa don| hdon| bill)?|invoice (?:no\.?|number)|receipt (?:no\.?|number))',
                       r'(?:no\.?|number|invoice (?:no\.?|number))'),
    'invoice_symbol': (r'(?:ky hieu(?: hoa don)?|invoice (?:symbol|series)|series)',
                       r'(?:invoice )?(?:symbol|series|serial)'),
    'invoice_date': (r'(?:ngay(?: lap| hoa don)?|invoice date|issue date|date of issue|date|issued)',
                     r'(?:invoice date|issue date|date of issue|date|issued)'),
}


def _document_header_fields(raw):
    """Link explicit header labels to a literal on the same or next line."""
    patterns = {
        key: re.compile(r'^(?:' + label + r')(?:\s*\(' + translation +
                        r'\))?(?=\s|[:;.#]|$)\s*[:;.#]?\s*(.*)$')
        for key, (label, translation) in _HEADER_LABELS.items()
    }
    values = {key: set() for key in patterns}
    for page in raw.split('\f'):
        lines = [_plain(' '.join(line.split())) for line in page.splitlines()]
        for index, line in enumerate(lines):
            if re.match(r'^(?:stt|ten hang|description|cong tien|subtotal|tong tien|grand total|ky ten)\b', line):
                break
            for key, pattern in patterns.items():
                match = pattern.fullmatch(line)
                if not match:
                    continue
                literal = match[1] or (lines[index + 1] if index + 1 < len(lines) else '')
                if key == 'invoice_date':
                    vietnamese = re.fullmatch(_VIETNAMESE_DATE_VALUE, literal)
                    if vietnamese:
                        try:
                            values[key].add(date(int(vietnamese[3]), int(vietnamese[2]), int(vietnamese[1])))
                        except ValueError:
                            pass
                    elif re.fullmatch(r'(?:\d{1,2}[/.-]\d{1,2}[/.-]\d{4}|\d{4}-\d{2}-\d{2})', literal):
                        value = _get_date([('', 'ngay ' + literal)])
                        if value is not None:
                            values[key].add(value)
                elif re.fullmatch(r'[a-z0-9][a-z0-9/-]{2,31}', literal) and re.search(r'\d', literal):
                    if key == 'invoice_symbol' or len(literal) >= 4:
                        values[key].add(literal.upper())
    return {key: next(iter(candidates)) if len(candidates) == 1 else None
            for key, candidates in values.items() if candidates}


def _buyer_and_tax(lines):
    fields = _party_fields(lines)
    return fields['buyer_name'], fields['buyer_tax_code']


def _financial_amounts(lines) -> tuple[Decimal | None, Decimal | None]:
    """Read explicitly labelled subtotal and VAT paid; no automatic guessing."""
    subtotal = vat_amount = None
    for _original, plain in _linked_amount_lines(lines):
        for field, pattern in (
            ("subtotal", r"\b(?:(?:cong|tong)\s*tien\s*hang(?:\s*\((?:chua vat|tam tinh)\))?|tien\s+hang\s+truoc\s+thue|subtotal|tien\s+truoc\s+thue)\s*[:;]?\s*([0-9][0-9.,]{0,20})\b"),
            ("vat", r"\b(?:tien\s+thue\s+gtgt|tien\s+thue\s+vat|vat\s+amount|tong\s+tien\s+thue)\s*[:;]?\s*([0-9][0-9.,]{0,20})\b"),
        ):
            match = re.search(pattern, plain)
            if match:
                number = money(match[1])
                if field == "subtotal" and subtotal is None:
                    subtotal = number
                if field == "vat" and vat_amount is None:
                    vat_amount = number
    return subtotal, vat_amount


def _qr_url(raw: str) -> str | None:
    for url in re.findall(r"https?://[^\s<>\"']{5,200}", raw, re.I):
        url = url.rstrip(".,;)")
        parsed = urlparse(url)
        if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
            return url
    return None


def extract_fields(raw: str, ext: str) -> dict:
    current = current_document_text(raw or "", preserve_line_gaps=True)
    lines = _lines(current)
    header = _document_header_fields(current)
    number = header['invoice_number'] if 'invoice_number' in header else _invoice_number(lines)
    issued = header['invoice_date'] if 'invoice_date' in header else _get_date(lines)
    parties = _party_fields(lines)
    seller, seller_tax = parties['seller_name'],parties['seller_tax_code']
    total, vat_rate = _amount_and_vat(lines)
    subtotal, vat_amount = _financial_amounts(lines)
    buyer, buyer_tax = parties['buyer_name'],parties['buyer_tax_code']
    fields = {
        "invoice_number": number,
        "invoice_symbol": header['invoice_symbol'] if 'invoice_symbol' in header else _invoice_symbol(lines),
        "invoice_date": issued,
        "seller_name": seller,
        "seller_tax_code": seller_tax,
        "buyer_name": buyer,
        "buyer_tax_code": buyer_tax,
        "subtotal": subtotal,
        "vat_amount": vat_amount,
        "total_amount": total,
        "vat_rate": vat_rate,
        "qr_url": _qr_url(raw or ""),
        "document_type": classify(ext, raw or ""),
    }
    # A screenshot of XML is still OCR: accept only explicitly paired tags,
    # never infer missing tags/characters or pretend it was native XML.
    if re.search(r'<eInvoice\s*>',raw or '',re.I):
        tags={'invoice_number':'InvoiceNo','invoice_symbol':'InvoiceSeries','invoice_date':'InvoiceDate',
              'seller_name':'SellerName','buyer_name':'BuyerName','seller_tax_code':'SellerTaxCode',
              'buyer_tax_code':'BuyerTaxCode','subtotal':'SubTotal','vat_amount':'VatAmount',
              'vat_rate':'VatRate','total_amount':'GrandTotal'}
        for key,tag in tags.items():
            values=set(re.findall(r'<'+tag+r'\s*>([^<>\n]+)</'+tag+r'\s*>',raw,re.I))
            if len(values)!=1 or fields.get(key) is not None:continue
            literal=next(iter(values)).strip()
            if key=='invoice_date':
                try:literal=date.fromisoformat(literal)
                except ValueError:continue
            elif key in ('subtotal','vat_amount','vat_rate','total_amount'):
                literal=_decimal_money(literal)
            elif key.endswith('_tax_code'):
                from .tax_identity import normalize_identifier
                literal=normalize_identifier(literal)
            fields[key]=literal
        if fields['invoice_number'] and fields['total_amount'] is not None:fields['document_type']='einvoice'
    # Not a calibrated AI/OCR probability, only a ratio of five populated fields.
    essential = ("invoice_number", "invoice_date", "seller_name", "seller_tax_code", "total_amount")
    fields["confidence_score"] = round(sum(fields[k] is not None for k in essential) / 5, 2)
    return fields


def validate(invoice, items=None, *, financial_context=None, tax_context=None):
    """Document-aware required fields plus the shared evidence-based arithmetic."""
    from .invoice_financials import arithmetic_rules, decimal
    from .tax_identity import normalize_identifier
    legacy_contract=not hasattr(invoice,'document_type')
    kind = getattr(invoice, 'document_type', 'einvoice')
    vat_invoice = kind == 'einvoice'
    tests = []
    if vat_invoice or invoice.invoice_number:
        tests.append(('INV-NO', bool(invoice.invoice_number), 'Thiếu số hóa đơn'))
    if kind != 'bill' or invoice.invoice_date:
        tests.append(('DATE', bool(invoice.invoice_date), 'Thiếu ngày lập hóa đơn'))
    for key,code in (('seller_tax_code','TAX-CODE'),('buyer_tax_code','BUYER-TAX')):
        tax = getattr(invoice,key,None)
        if tax is not None or (vat_invoice and key=='seller_tax_code') or legacy_contract:
            observation=(tax_context or {}).get('roles',{}).get(key.split('_')[0],{})
            personal=(observation.get('state')=='extracted' and observation.get('kind')=='personal_identifier'
                      and observation.get('value')==tax and bool(re.fullmatch(r'\d{12}',tax or '')))
            tests.append((code,personal or normalize_identifier(tax) is not None,
                          'Thiếu hoặc sai định dạng mã số thuế đã nhận diện'))
    total = decimal(invoice.total_amount)
    tests.append(('TOTAL', total is not None and total >= 0, 'Thiếu hoặc sai tổng thanh toán'))
    raw_rate=getattr(invoice,'vat_rate',None)
    if raw_rate is not None:
        rate=decimal(raw_rate)
        tests.append(('VAT-RATE',rate in (Decimal('0'),Decimal('5'),Decimal('8'),Decimal('10')),'Thuế suất ngoài các mức nghiệp vụ được hỗ trợ; cần kiểm tra.'))
    if kind == 'unknown':
        tests.append(('DOCUMENT-TYPE',False,'Chưa xác định được loại chứng từ'))
    fields = {key:getattr(invoice,key,None) for key in
              ('subtotal','vat_amount','vat_rate','total_amount','document_type','currency')}
    fields['currency'] = fields['currency'] or 'VND'
    if legacy_contract:fields['document_type']=kind
    rows = [{key:(item.get(key) if isinstance(item,dict) else getattr(item,key,None))
             for key in ('description','quantity','unit_price','amount')} for item in (items or [])]
    context = dict(financial_context or {})
    if context.get('item_table_observed') and not rows:
        tests.append(('ITEM-EVIDENCE',False,'Có bảng hàng hóa trên chứng từ nhưng chưa đọc được dòng hàng; cần kiểm tra.'))
    if context.get('seller_label_observed') and not getattr(invoice,'seller_name',None):
        tests.append(('SELLER-EVIDENCE',False,'Có vùng người bán/cửa hàng nhưng chưa đọc được tên; cần kiểm tra.'))
    # Without source evidence, a discrepancy stays a discrepancy. Never infer a
    # discount from the difference between total and subtotal.
    checks = arithmetic_rules(fields,rows,context)
    if raw_rate is not None and decimal(raw_rate) is None and not any(code=='VAT-ARITH' for code,_,_ in checks):
        checks.append(('VAT-ARITH',False,'Thuế suất không phải số hữu hạn; không thể đối chiếu VAT.'))
    if legacy_contract:
        checks=[check for check in checks if check[0] not in ('ARITH-EVIDENCE','VAT-EVIDENCE')]
    if kind == 'bill' and fields['subtotal'] is None and fields['vat_amount'] is None:
        checks = [check for check in checks if check[0] not in ('ITEM-SUM','VAT-ARITH','ARITH','ARITH-EVIDENCE')]
    tests.extend(checks)
    return tests


# Task bridges: keep the main parser contracts; new finance observations are independent.
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from .invoice_financials import current_document_text
_coverage_observations=ContextVar('ocr_extraction_coverage',default=None)
MAX_OCR_PAGES=12
MAX_OCR_TEXT_CHARS=60_000
def _total_cell_bounds(image,row,label):
    """Use actual table borders or OCR word boxes; never fixed page columns."""
    top=min(w[1] for w in label);bottom=max(w[3] for w in label)
    height=max(9,bottom-top);label_right=max(w[2] for w in label)
    y0,y1=max(0,int(top-height*.25)),min(image.height,int(bottom+height*.2))
    # Long vertical rules survive across neighbouring rows, unlike digit stems.
    try:
        import cv2
        import numpy as np
        band_top=max(0,int(top-height*2));band_bottom=min(image.height,int(bottom+height*2))
        band=np.asarray(image.crop((0,band_top,image.width,band_bottom)).convert('L'))
        binary=cv2.threshold(band,0,255,cv2.THRESH_BINARY_INV+cv2.THRESH_OTSU)[1]
        rules=cv2.morphologyEx(binary,cv2.MORPH_OPEN,np.ones((max(18,int(band.shape[0]*.65)),1),np.uint8))
        xs=np.where((rules>0).sum(axis=0)>=band.shape[0]*.65)[0]
        groups=[]
        for x in xs:
            if groups and x-groups[-1][-1]<=3:groups[-1].append(int(x))
            else:groups.append([int(x)])
        borders=[sum(g)/len(g) for g in groups]
        if len(borders)>=2:
            left,right=borders[-2:]
            if left>label_right and image.width*.045<=right-left<=image.width*.5:
                return (int(left)+3,y0,min(image.width,int(right)-2),y1)
    except Exception:
        # Optional geometric recovery must never discard the primary OCR text.
        pass
    candidates=[w for w in row if w[0]>label_right and _money_from_numeric_crop(str(w[4])) is not None]
    if not candidates:return None
    word=max(candidates,key=lambda w:w[2]);pad=max(2,int(height*.2))
    return (max(int(label_right)+1,int(word[0])-pad),y0,min(image.width,int(word[2])+pad),y1)


def _payable_label_words(row):
    """Match a payment label, not the neighbouring numeric cells or VAT header."""
    label=[w for w in row if not re.fullmatch(r"[\d.,%|()]+", str(w[4]).strip())]
    plain=" ".join(_plain(str(w[4])) for w in label)
    if _financial_row_kind(plain) in ('vat_amount','subtotal'):return []
    tokens=set(re.findall(r"[a-z]+",plain))
    if not ('tong' in tokens or {'cong','tien','thanh','toan'}<=tokens or {'grand','total'}<=tokens or {'total','amount'}<=tokens or {'amount','due'}<=tokens):
        return []
    targets=('tong tien thanh toan','tong cong thanh toan','tong cong tien thanh toan','tong thanh toan','tong tien phai thanh toan','grand total','total amount','amount due')
    candidates=[(SequenceMatcher(None," ".join(_plain(str(w[4])) for w in label[start:start+size]).strip('():;.,'),target).ratio(),start,size)
               for start in range(len(label)) for size in range(2,min(9,len(label)-start+1)) for target in targets]
    score,start,size=max(candidates,default=(0,0,0))
    return label[start:start+size] if score>=.77 else []


def _coverage_finding(code, reason, **details):
    observations = _coverage_observations.get()
    if observations is not None:
        finding = {'code': code, 'reason': reason, 'incomplete': True,
                   'requires_review': True, **details}
        if finding not in observations:
            observations.append(finding)


@contextmanager
def capture_extraction_coverage():
    observations = []
    token = _coverage_observations.set(observations)
    try:
        yield observations
    finally:
        _coverage_observations.reset(token)


def currency_observation(raw):
    """Use explicit printed currency labels; never infer USD from a '$' sign."""
    plain=_plain(raw or '')
    codes=set(re.findall(r'\b(?:don vi tien te|tien te|currency|dvtte)\s*(?:\([^\n)]{0,35}\)\s*)?[:：]?\s*([a-z]{3})\b',plain))
    if len(codes)>1:return {'state':'conflicting','codes':sorted(code.upper() for code in codes)}
    if codes:return {'state':'observed','code':next(iter(codes)).upper()}
    return {'state':'not_observed'}


def _observed_vat_rates(lines):
    rates = set()
    for _original, plain in lines:
        for match in re.finditer(r'\b(?:thue\s+suat(?:\s+gtgt)?|vat\s*rate)\s*[:;]?\s*(\d{1,2}(?:[.,]\d+)?)\s*%', plain):
            rate = Decimal(match[1].replace(',', '.'))
            if 0 <= rate <= 100:
                rates.add(rate)
    return rates


def _xml_decimal(raw, tag, *, quantity=False):
    """XML decimal literals use '.' as a decimal point, not VND grouping.

    Keep missing/zero distinct and decline unsupported database precision;
    never round source values silently or pass money through binary floats.
    """
    if raw is None or not str(raw).strip():
        return None
    literal = str(raw).strip()
    if len(literal) > 100:
        return None
    try:
        value = (Decimal(literal) if re.fullmatch(r'\+?\d+(?:\.\d+)?', literal)
                 else _spatial_quantity(literal) if quantity else _decimal_money(literal))
        limit = Decimal('999999999999999.999') if quantity else Decimal('9999999999999999.99')
        quantum = Decimal('.001') if quantity else Decimal('.01')
        if value is None or not value.is_finite() or value < 0 or value > limit:
            return None
        if value != value.quantize(quantum):
            _coverage_finding('XML_NUMERIC_PRECISION_UNSUPPORTED',
                              'Giá trị XML vượt độ chính xác cột hiện có; giữ nguồn, không làm tròn hoặc tự điền.', field=tag)
            return None
        return value
    except (InvalidOperation, ValueError, TypeError):
        return None


def _decimal_money(raw):
    """Parse printed money without losing cents through a binary float."""
    if raw is None or str(raw).strip() == "":
        return None
    s = re.sub(r'^\s*(?:VND|VNĐ|₫)\s*|\s*(?:VND|VNĐ|dong|đ|d|₫)\s*$', '', str(raw), flags=re.I).strip()
    if re.search(r'\s', s):
        if not re.fullmatch(r'-?\d{1,3}(?:\s+\d{3})+(?:[.,]\d{1,2})?', s):
            return None
        s = ''.join(s.split())
    if not re.fullmatch(r'-?\d+(?:[.,]\d+)*', s):
        return None
    if not s or s in ("-", ".", ","):
        return None
    if "," in s and "." in s:
        decimal_sep = ',' if s.rfind(',') > s.rfind('.') else '.'
        grouped, fraction = s.rsplit(decimal_sep, 1)
        thousands_sep = '.' if decimal_sep == ',' else ','
        if not re.fullmatch(rf'-?\d{{1,3}}(?:{re.escape(thousands_sep)}\d{{3}})+', grouped) or not 1 <= len(fraction) <= 2:
            return None
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif s.count(".") > 1:
        if not re.fullmatch(r'-?\d{1,3}(?:\.\d{3})+', s):
            return None
        s = s.replace(".", "")
    elif s.count(",") > 1:
        if not re.fullmatch(r'-?\d{1,3}(?:,\d{3})+', s):
            return None
        s = s.replace(",", "")
    elif "," in s:
        a, b = s.rsplit(",", 1)
        s = (a + b) if len(b) == 3 else (a + "." + b)
    elif "." in s:
        a, b = s.rsplit(".", 1)
        s = (a + b) if len(b) == 3 else s
    try:
        value = Decimal(s)
        if not value.is_finite() or value < 0 or value > Decimal("9999999999999999"):
            return None
        return value
    except (InvalidOperation, ValueError, OverflowError):
        return None


def _spatial_quantity(cell: str) -> Decimal | None:
    value = " ".join((cell or "").split()).strip()
    if re.fullmatch(r"\d{1,8}(?:[.,]\d{1,4})?", value):
        # Quantity separators are decimal marks, not VND thousands groups.
        return Decimal(value.replace(',', '.'))
    return None


_legacy_main_total_recovery=_recover_total_from_image
def _recover_total_from_image(image) -> Decimal | None:
    """Recover only from a labelled, spatially bounded cell and two OCR reads.

    Dense invoices can put VAT and payable totals in adjacent columns. The old
    fixed 65%/82% crops mixed these cells and cut the rightmost printed digits.
    Their rejection was safe but prevented a valid total from being extracted.
    """
    from PIL import Image,ImageOps
    had_label=False
    bounded_attempted=False
    for psm in (11,6):
        if psm==6 and not had_label:break
        try:words=_tesseract_word_boxes(image,psm=psm)
        except (pytesseract.TesseractError,RuntimeError):continue
        findings=set();attempts=0
        for row in _spatial_lines(words):
            label=_payable_label_words(row)
            if not label:continue
            had_label=True
            bounds=_total_cell_bounds(image,row,label)
            if bounds is None:continue
            left,top,right,bottom=bounds
            if right<=left or bottom<=top:continue
            bounded_attempted=True
            attempts+=1
            crop=ImageOps.autocontrast(image.crop(bounds).convert('L'))
            if crop.width*crop.height<=1_000_000:crop=crop.resize((crop.width*3,crop.height*3),Image.Resampling.LANCZOS)
            crop=ImageOps.expand(crop,border=8,fill='white')
            values=[]
            for mode in (7,13):
                try:
                    literal=pytesseract.image_to_string(crop,lang='eng',config=f'--psm {mode} -c tessedit_char_whitelist=0123456789.,%',timeout=12)
                except (pytesseract.TesseractError,RuntimeError):continue
                value=_decimal_money(literal.strip())
                if value is not None:values.append(value)
            if len(values)==2 and values[0]==values[1]:findings.add(values[0])
            if attempts>=3:break
        if len(findings)>1:return None
        if len(findings)==1:return next(iter(findings))
    return None if bounded_attempted else _legacy_main_total_recovery(image)


def _spatial_lines(words) -> list[list[tuple[float, float, float, float, str]]]:
    """Cluster OCR/PDF words into visual rows using their bounding boxes."""
    from statistics import median
    ordered = sorted(words, key=lambda word: ((word[1]+word[3])/2, word[0]))
    rows: list[list[tuple[float, float, float, float, str]]] = []
    for word in ordered:
        if not word[4] or not str(word[4]).strip(' |_'):
            continue
        center=(word[1]+word[3])/2
        if rows and abs(center-median((w[1]+w[3])/2 for w in rows[-1])) <= max(2.5,median([word[3]-word[1],*[w[3]-w[1] for w in rows[-1]]])*.55):
            rows[-1].append(word)
        else:
            rows.append([word])
    return [sorted(row, key=lambda word: word[0]) for row in rows]


def _tesseract_word_boxes(image, psm=6) -> list[tuple[float, float, float, float, str]]:
    data = pytesseract.image_to_data(
        image, lang="vie+eng", config=f"--psm {psm}", output_type=pytesseract.Output.DICT, timeout=35
    )
    return [
        (float(data["left"][i]), float(data["top"][i]),
         float(data["left"][i] + data["width"][i]),
         float(data["top"][i] + data["height"][i]), str(data["text"][i]))
        for i in range(len(data.get("text", []))) if str(data["text"][i]).strip()
    ]


def _extract_spatial_table_items(words, column_edges=None, cell_reader=None):
    """Map printed cells to header-defined columns, without arithmetic inference."""
    rows = _spatial_lines(words)
    anchors, result, pending = None, [], []
    header_parts={};header_y=None
    for row_index,row in enumerate(rows):
        text = ' '.join(str(w[4]) for w in row)
        plain = _plain(text)
        if _is_summary_or_party_line(text):
            if anchors:
                break
            continue
        # Headers can span two visual lines. Keep column origins, not offsets
        # in flattened text; grid borders are unnecessary.
        detected = {}
        for i, word in enumerate(row):
            token = _plain(str(word[4])).strip(' .():')
            following = _plain(str(row[i+1][4])).strip(' .():') if i+1 < len(row) else ''
            if following not in ('luong','gia','vi','tien'):
                wanted={'so':('luong',),'don':('gia','vi'),'thanh':('tien',)}.get(token,())
                below=[w for next_row in rows[max(0,row_index-2):row_index+3] if next_row is not row for w in next_row
                       if abs((w[0]+w[2]-word[0]-word[2])/2)<max((word[2]-word[0])*2,80)
                       and abs(w[1]-word[1])<3*(word[3]-word[1])]
                vertical=next((_plain(str(w[4])).strip(' .():') for w in below if _plain(str(w[4])).strip(' .():') in wanted),None)
                if vertical:following=vertical
            key = None
            compact=re.sub(r'\W','',token)
            if compact.startswith('tenhang') or token in ('description','product','dien') or token == 'ten' or token=='hang' and following.startswith('hoa'): key = 'description'
            elif token in ('stt','no'): key = 'line_no'
            elif compact.startswith('donvi') or token in ('dvt','đvt') or token == 'unit' and following != 'price' or token=='don' and following=='vi': key = 'unit'
            elif compact=='soluong' or token in ('sl','qty','quantity') or token == 'so' and (following.startswith('luong') or bool(header_parts.get('unit_price') and header_parts.get('amount'))): key = 'quantity'
            elif compact=='dongia' or token == 'unit' and following == 'price' or token == 'don' and following == 'gia': key = 'unit_price'
            elif compact=='thanhtien' or token == 'amount' or token == 'thanh' and following == 'tien': key = 'amount'
            if key:
                detected[key] = (word[0], word[2])
        data_row=any(re.search(r'\d[.,]\d|^\d{4,}$',str(w[4])) for w in row)
        if detected and not data_row:
            y=min(w[1] for w in row)
            if header_y is not None and y-header_y>max(20,3*max(w[3]-w[1] for w in row)):
                header_parts={}
            header_parts.update(detected)
            header_y=y
        if 'description' in header_parts and 'amount' in header_parts and detected and not data_row:
            anchors = dict(header_parts)
            pending = []
            continue
        if anchors and detected and not any(re.search(r'\d', str(w[4])) for w in row):
            anchors.update(detected)
            continue
        if not anchors or 'amount' not in anchors:
            continue
        ordered = sorted(anchors, key=lambda k: anchors[k][0])
        bounds = [(anchors[a][1]+anchors[b][0])/2 for a,b in zip(ordered,ordered[1:])]
        if column_edges:
            slots={key:sum((anchors[key][0]+anchors[key][1])/2>edge for edge in column_edges) for key in ordered}
            if len(set(slots.values()))==len(ordered):
                bounds=[next((edge for edge in column_edges if sum(anchors[a])/2<edge<sum(anchors[b])/2),bound)
                        for a,b,bound in zip(ordered,ordered[1:],bounds)]
        cells = {key: [] for key in ordered}
        for word in row:
            center = (word[0]+word[2])/2
            slot = sum(center > boundary for boundary in bounds)
            key = ordered[slot]
            if key == 'line_no' and not re.fullmatch(r'\d+[.)]?',str(word[4])):
                key = 'description'
            cells[key].append(str(word[4]))
        cells = {key:' '.join(value).strip(' |') for key,value in cells.items()}
        bounded=bool(column_edges) and all(any(abs(bound-edge)<2 for edge in column_edges) for bound in bounds)
        if cell_reader and bounded and cells.get('description') and any(re.search(r'\d',cells.get(k,'')) for k in ('line_no','quantity','unit_price','amount')):
            y0=min(w[1] for w in row);y1=max(w[3] for w in row)
            for index,key in enumerate(ordered):
                if key=='line_no':continue
                left=bounds[index-1] if index else min(w[0] for w in row)-4
                right=bounds[index] if index<len(bounds) else max(w[2] for w in row)+4
                literal=cell_reader((left,y0-4,right,y1+4),key)
                if literal:
                    literal=literal.strip(' |')
                    numeric=key in ('quantity','unit_price','amount')
                    valid=(_spatial_quantity(literal) if key=='quantity' else _decimal_money(literal)) is not None if numeric else True
                    existing=(_spatial_quantity(cells[key]) if key=='quantity' else _decimal_money(cells[key])) if numeric else None
                    proposed=(_spatial_quantity(literal) if key=='quantity' else _decimal_money(literal)) if numeric else None
                    if numeric and valid and existing is not None and existing!=proposed:
                        confirmation=cell_reader((left,y0-4,right,y1+4),key+':confirm')
                        confirmed=(_spatial_quantity(confirmation or '') if key=='quantity' else _decimal_money(confirmation))
                        if confirmed==proposed and len(re.sub(r'\D','',literal))>=len(re.sub(r'\D','',cells[key])):cells[key]=literal
                        else:cells[key]=''
                    elif valid and (numeric or len(re.sub(r'\W','',literal))>=len(re.sub(r'\W','',cells[key]))*.8) and (numeric or key!='unit' or not re.fullmatch(r'[^\W\d_]+',cells[key],re.U) or _plain(cells[key])==_plain(literal)):
                        cells[key]=literal
        description = cells.get('description','').strip(' |_:;=—-.')
        if cells.get('unit'):cells['unit']=cells['unit'].strip(' |_:;=—-.')
        amount = _decimal_money(cells.get('amount'))
        if amount is not None and description and re.search(r'[a-z]',_plain(description)):
            if pending:
                description = ' '.join([*pending,description])
            result.append({'line_no':len(result)+1, 'description':description[:2000],
                           'unit':cells.get('unit') or None,
                           'quantity':_spatial_quantity(cells.get('quantity','')),
                           'unit_price':_decimal_money(cells.get('unit_price')),
                           'amount':amount})
            pending = []
        elif description and re.search(r'[a-z]',_plain(description)) and not any(cells.get(k) for k in ('unit','quantity','unit_price','amount')):
            # Only description-column continuations inside the active table.
            if result:
                result[-1]['description'] = (result[-1]['description']+' '+description)[:2000]
            else:
                pending.append(description)
    return result


def _image_spatial_items(image, observed=None, word_filter=None):
    # Remove long ruling lines only; preserve original pixel coordinates.
    prepared=image
    edges=[]
    try:
        import cv2
        import numpy as np
        from PIL import Image
        gray=np.asarray(image.convert('L'))
        mask=cv2.threshold(gray,0,255,cv2.THRESH_BINARY_INV+cv2.THRESH_OTSU)[1]
        horizontal=cv2.morphologyEx(mask,cv2.MORPH_OPEN,cv2.getStructuringElement(cv2.MORPH_RECT,(max(40,image.width//25),1)))
        vertical=cv2.morphologyEx(mask,cv2.MORPH_OPEN,cv2.getStructuringElement(cv2.MORPH_RECT,(1,max(40,image.height//25))))
        counts=(vertical>0).sum(axis=0)
        groups=[]
        for x in np.flatnonzero(counts>image.height*.10):
            if groups and x-groups[-1][-1]<=3:groups[-1].append(int(x))
            else:groups.append([int(x)])
        edges=[sum(group)/len(group) for group in groups]
        clean=gray.copy();clean[cv2.bitwise_or(horizontal,vertical)>0]=255
        prepared=Image.fromarray(clean)
    except ImportError:pass
    try:words = _tesseract_word_boxes(prepared)
    finally:
        if prepared is not image:prepared.close()
    if observed is not None:
        observed['words'] = words
    if edges:
        header=next((w for w in words if _plain(w[4]).strip(' :') in ('stt','description')),None)
        if header:
            top=int(header[1]);end=image.height
            for row in _spatial_lines(words):
                text=' '.join(w[4] for w in row)
                if min(w[1] for w in row)>top+3*(header[3]-header[1]) and re.match(r'^(?:cong|tong|subtotal|grand|thue|tien thue|chiet khau)\b',_plain(text)):
                    end=int(min(w[1] for w in row));break
            counts=(vertical[max(0,top):max(top+1,end),:]>0).sum(axis=0)
            groups=[]
            for x in np.flatnonzero(counts>(end-top)*.65):
                if groups and x-groups[-1][-1]<=3:groups[-1].append(int(x))
                else:groups.append([int(x)])
            edges=[sum(group)/len(group) for group in groups]
    from time import monotonic
    budget=[0];deadline=monotonic()+12
    def read_cell(box,key):
        if budget[0]>=60 or monotonic()>deadline:return None
        budget[0]+=1
        left,top,right,bottom=box
        box=(max(0,int(left)+2),max(0,int(top)),min(image.width,int(right)-2),min(image.height,int(bottom)))
        if box[2]<=box[0] or box[3]<=box[1]:return None
        with image.crop(box) as crop:
            try:return pytesseract.image_to_string(crop,lang='vie+eng',config='--psm 6' if key.endswith(':confirm') else '--psm 7',timeout=3).strip()
            except (RuntimeError,pytesseract.TesseractError):return None
    items=_extract_spatial_table_items(word_filter(words) if word_filter else words,edges,read_cell if len(edges)>=3 else None)
    summary={};observations=[]
    for row in _spatial_lines(words):
        text=' '.join(w[4] for w in row);key=_financial_row_kind(text)
        if not re.match(r'^(?:cong|tong|tien|thue|subtotal|grand|total|vat)\b',_plain(text)):continue
        if key not in ('subtotal','vat_amount','total_amount'):continue
        # Monetary evidence must be on the same visual row, right of its label.
        numbers=[w for w in row if _decimal_money(w[4]) is not None and w[0]>(min(v[0] for v in row)+max(v[2] for v in row))/2]
        if len(numbers)!=1:continue
        word=numbers[0];pad=max(4,(word[3]-word[1])*.2)
        box=(word[0]-pad,word[1]-pad,word[2]+pad,word[3]+pad)
        first=read_cell(box,key);second=read_cell(box,key+':confirm')
        value=_decimal_money(first)
        if value is not None and value==_decimal_money(second):
            summary.setdefault(key,set()).add(value)
            observations.append({'field':key,'value':str(value),'bbox':box,'source':'labelled_numeric_cell_two_reads'})
    if observed is not None:
        observed['summary_fields']={key:next(iter(values)) for key,values in summary.items() if len(values)==1}
        observed['summary_evidence']=observations
    return items


def spatial_party_fields(words):
    """Split genuinely side-by-side labelled party regions before reading MST."""
    rows = _spatial_lines(words)
    for index,row in enumerate(rows):
        labels = []
        for i,word in enumerate(row):
            token = _plain(str(word[4])).strip(':')
            tail = _plain(' '.join(str(w[4]) for w in row[i:i+5]))
            role = ('seller' if token in ('seller','supplier') or re.match(r'don vi ban hang\b',tail) else
                    'buyer' if token == 'buyer' or re.match(r'(?:don vi mua hang|nguoi mua)\b',tail) else None)
            if role:
                labels.append((role,word[0]))
        origins = dict(labels)
        if set(origins) != {'seller','buyer'} or origins['buyer'] <= origins['seller']:
            continue
        divider = origins['buyer']-max(w[3]-w[1] for w in row)*.5
        blocks = {'seller':[],'buyer':[]}
        for candidate in rows[index:]:
            text = ' '.join(str(w[4]) for w in candidate)
            if re.match(r'^(?:stt|description|ten hang)',_plain(text)):
                break
            for role in blocks:
                cells = [str(w[4]) for w in candidate if ((w[0]+w[2])/2 < divider)==(role=='seller')]
                if cells:
                    blocks[role].append(' '.join(cells))
        result = {}
        for role,lines in blocks.items():
            values = _party_fields(_lines('\n'.join(lines)))
            for suffix in ('name','tax_code'):
                key = role+'_'+suffix
                if values.get(key) is not None:
                    result[key] = values[key]
        if result:
            return result
    return {}


def read_party_name_regions(image,words,fields):
    """Two local reads may restore accents only, never change name letters."""
    import unicodedata
    result={}
    canonical=lambda value:' '.join(str(value).casefold().split()).strip(' .|')
    for key in ('seller_name','buyer_name'):
        value=fields.get(key)
        if not value:continue
        folded=_plain(value);found=None
        for row in _spatial_lines(words):
            for start in range(len(row)):
                for end in range(start+1,min(len(row),start+25)+1):
                    part=row[start:end]
                    if _plain(' '.join(w[4] for w in part))==folded:
                        found=part;break
                if found:break
            if found:break
        if not found:continue
        pad=max(4,max(w[3]-w[1] for w in found)*.2)
        box=(max(0,int(min(w[0] for w in found)-pad)),max(0,int(min(w[1] for w in found)-pad)),
             min(image.width,int(max(w[2] for w in found)+pad)),min(image.height,int(max(w[3] for w in found)+pad)))
        with image.crop(box) as crop:
            try:
                first=pytesseract.image_to_string(crop,lang='vie+eng',config='--psm 7',timeout=3).strip()
                second=pytesseract.image_to_string(crop,lang='vie',config='--psm 7',timeout=3).strip()
            except (RuntimeError,pytesseract.TesseractError):continue
        if canonical(first)==canonical(second) and _plain(canonical(first))==_plain(canonical(value)):
            accents=lambda s:sum(unicodedata.combining(c)>0 for c in unicodedata.normalize('NFD',s))
            if accents(first)>accents(value):result[key]=first.strip(' .|')
    return result
