"""Local invoice XML checks and the fixed vocabulary safe for AI review."""
from decimal import Decimal
import re

from .extraction import _parse_xml, _xml_has_invoice_structure, _xml_local_tag


XML_ISSUE_CODES = frozenset({
    'xml_structure', 'xml_missing_header', 'xml_tax_identity', 'xml_missing_total',
    'xml_incomplete_lines', 'xml_line_arithmetic', 'xml_total_arithmetic', 'xml_vat_mismatch',
})


def inspect_invoice_xml(data, fields, items):
    try:
        root = _parse_xml(data)
    except (ValueError, SyntaxError):
        return {'status': 'invalid_xml', 'issues': ['xml_structure'], 'signature': 'unknown'}
    tags = {_xml_local_tag(node.tag).lower() for node in root.iter()}
    signature = 'present_unverified' if 'signature' in tags else 'not_present'
    issues = []
    if not _xml_has_invoice_structure(root):
        issues.append('xml_structure')
    if any(not fields.get(key) for key in ('invoice_number', 'invoice_date', 'seller_name')):
        issues.append('xml_missing_header')
    if (not fields.get('seller_tax_code') or any(
            value and not re.fullmatch(r'[0-9]{10}(?:-?[0-9]{3})?', str(value))
            for value in (fields.get('seller_tax_code'), fields.get('buyer_tax_code')))):
        issues.append('xml_tax_identity')
    if fields.get('total_amount') is None:
        issues.append('xml_missing_total')
    item_nodes = sum(_xml_local_tag(node.tag).lower() == 'hhdvu' for node in root.iter())
    if not items or item_nodes > len(items):
        issues.append('xml_incomplete_lines')
    if any(all(row.get(key) is not None for key in ('quantity', 'unit_price', 'amount'))
           and abs(Decimal(str(row['quantity'])) * Decimal(str(row['unit_price'])) - Decimal(str(row['amount']))) > 1
           for row in items):
        issues.append('xml_line_arithmetic')
    subtotal, vat, total = (fields.get(key) for key in ('subtotal', 'vat_amount', 'total_amount'))
    if all(value is not None for value in (subtotal, vat, total)) and not tags & {'ttcktmai', 'stckmai', 'tgtckmai'}:
        if abs(Decimal(str(subtotal)) + Decimal(str(vat)) - Decimal(str(total))) > 1:
            issues.append('xml_total_arithmetic')
    rate = fields.get('vat_rate')
    if (all(value is not None for value in (subtotal, vat, rate)) and not tags & {'ttcktmai', 'stckmai', 'tgtckmai'}
            and abs(Decimal(str(subtotal)) * Decimal(str(rate)) / 100 - Decimal(str(vat))) > 1):
        issues.append('xml_vat_mismatch')
    return {'status': 'needs_review' if issues else 'local_checks_passed', 'issues': issues, 'signature': signature}
