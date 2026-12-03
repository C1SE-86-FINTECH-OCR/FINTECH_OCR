import assert from 'node:assert/strict';
import test from 'node:test';
import { adapters, fillPortal } from '../extensions/invoice-lookup/adapters.js';

test('Autofill operates only at the intended route and uses a unique exact match', () => {
  class Text {
    type = 'text';
    events = [];
    #value = '';
    get value() { return this.#value; }
    set value(value) { this.#value = value; }
    getClientRects() { return [{}]; }
    dispatchEvent(event) { this.events.push(event.type); }
  }
  class Select extends Text {
    options = [{ value: '01', text: '01' }, { value: '02', text: '02' }];
  }
  globalThis.HTMLInputElement = Text;
  globalThis.HTMLSelectElement = Select;
  globalThis.getComputedStyle = () => ({ visibility: 'visible' });
  const fields = adapters.vnpt.fields;
  const matches = { [fields.lookup_code]: [new Text()], [fields.invoice_template]: [new Select()],
    [fields.invoice_number]: [new Text(), new Text()] };
  globalThis.document = { querySelectorAll: selector => matches[selector] ?? [] };
  globalThis.location = { href: 'https://different.example.org/Portal/SearchToken' };
  const { url } = adapters.vnpt;
  assert.deepEqual(fillPortal(url, url, fields, {}), { filled: 0, mismatch: true });
  globalThis.location = { href: url };
  assert.deepEqual(fillPortal(url, url, fields, { lookup_code: 'CONFIRMED-01', invoice_template: '02',
    invoice_number: '50', captcha: 'untouched' }), { filled: 2, mismatch: false });
  assert.equal(matches[fields.lookup_code][0].value, 'CONFIRMED-01');
  assert.equal(matches[fields.invoice_template][0].value, '02');
  assert.deepEqual(matches[fields.lookup_code][0].events, ['input', 'change']);
  assert.equal(matches[fields.invoice_number][0].value, '');
});
