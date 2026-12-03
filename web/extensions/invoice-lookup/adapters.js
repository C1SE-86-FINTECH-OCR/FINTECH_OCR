// Routes and field IDs checked in the providers' public lookup HTML.
export const adapters = {
  asia: { url: 'https://asiainvoice.vn/tra-cuu', fields: { lookup_code: 'input#FKey[name="FKey"]' } },
  misa: { url: 'https://www.meinvoice.vn/tra-cuu/', fields: { lookup_code: 'input#txtCode[name="txtCode"]' } },
  fpt: { url: 'https://fpt.vn/einvoice/vi', fields: { lookup_code: 'input#search-code' } },
  vnpt: { url: 'https://xemhoadon32.vnpt.vn/Portal/SearchToken', fields: {
    lookup_code: 'input#Fkey[name="Fkey"]', seller_tax_code: 'input#CodeTax[name="CodeTax"]',
    invoice_template: 'select#Pattern[name="Pattern"]', invoice_symbol: 'select#Serial[name="Serial"]',
    invoice_number: 'input#InvNo[name="InvNo"]',
  } },
};

export function fillPortal(expected, selected, fields, values) {
  const route = url => {
    const parts = new URL(url);
    return parts.origin + parts.pathname.replace(/\/$/, '');
  };
  if (route(location.href) !== route(expected) || route(selected) !== route(expected)) return { filled: 0, mismatch: true };
  let filled = 0;
  for (const [key, selector] of Object.entries(fields)) {
    const value = values[key];
    if (typeof value !== 'string' || !value || value.length > 100 || !/^[\p{L}\p{N} ./_-]+$/u.test(value)) continue;
    const matches = document.querySelectorAll(selector);
    if (matches.length !== 1) continue;
    const input = matches[0];
    if (input.disabled || input.readOnly || !input.getClientRects().length || getComputedStyle(input).visibility !== 'visible') continue;
    if (input instanceof HTMLSelectElement) {
      const matches = [...input.options].filter(option => !option.disabled && option.value
        && (option.value === value || option.text.trim() === value));
      if (matches.length !== 1) continue;
      input.value = matches[0].value;
    } else if (input instanceof HTMLInputElement && input.type === 'text') {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, value);
    } else continue;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
    filled++;
  }
  return { filled, mismatch: false };
}
