import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { canSaveVisionSelection, requestVision, stageVisionCell, visionCells, visionStatusMessage, visionTargets } from '../src/invoiceVision.js';

const employee = { role: 'employee' };
const field = 'items[1].unit';
const target = { field, item_id: 11, line_no: 1, evidence_state: 'conflict' };
const item = { id: 11, line_no: 1, description: 'Mặt hàng', unit: '', amount: '268000' };
const view = { version: 1, status: 'available', extraction_run_id: 4, revision: 'revision', targets: [target] };
const data = { id: 2, document_type: 'bill', extraction_state: { status: 'completed', run_id: 4 },
  items: [item], vision_assistance: view };
const response = { status: 'completed', version: 1, extraction_run_id: 4, revision: 'revision', request_key: 'request',
  proposal: { cells: [{ field, value: { value: 'Thùng', evidence: '10 Thùng' } },
    { field: 'items[1].amount', value: { value: '999', evidence: '999' } }] } };

test('Only eligible item text cells are available to an employee with edit access', () => {
  assert.deepEqual(visionTargets(data, employee, true), [target]);
  assert.deepEqual(visionTargets({ ...data, vision_assistance: { ...view, targets: [] } }, employee, true), []);
  assert.deepEqual(visionTargets(data, { role: 'accountant' }, true), []);
  assert.deepEqual(visionTargets(data, employee, false), []);
  assert.deepEqual(visionTargets({ ...data, items: [] }, employee, true), []);
});

test('Proposal staging edits one form cell and can be discarded without persisting', () => {
  const saved = { items: [item] };
  const staged = stageVisionCell(saved, data, [target], response, field);
  assert.deepEqual(staged, { items: [{ ...item, unit: 'Thùng' }] });
  assert.equal(data.items[0].unit, '');
  assert.deepEqual(visionCells(view, [target], response).map(cell => cell.field), [field]);
  const page = readFileSync(new URL('../src/InvoiceDetailPage.jsx', import.meta.url), 'utf8');
  assert.match(page, /function discardDraft\(\) \{\s*const draft = invoiceDraft\(data\);\s*setForm\(draft\);\s*setSavedDraft\(JSON.stringify\(draft\)\);\s*setVisionSelection\(null\);/);
  assert.doesNotMatch(page.split('function stageProposal')[1].split('function discardDraft')[0], /\b(api|send|save)\(/);
});

test('A stale revision, replaced row or locked invoice prevents staging or saving', () => {
  const form = { items: [item] };
  assert.deepEqual(visionCells(view, [target], { ...response, extraction_run_id: 3 }), []);
  assert.equal(stageVisionCell(form, data, [target], { ...response, revision: 'old' }, field), null);
  assert.equal(stageVisionCell({ items: [{ ...item, id: 12 }] }, data, [target], response, field), null);
  assert.equal(canSaveVisionSelection(response, { ...view, revision: 'new' }, form, data), false);
  assert.equal(canSaveVisionSelection(response, undefined, form, data), false);
});

test('Only an explicit click dispatches the batched Gemini request', async () => {
  const panel = readFileSync(new URL('../src/InvoiceVisionPanel.jsx', import.meta.url), 'utf8');
  assert.match(panel, /onClick=\{handleRequest\}/);
  assert.match(panel, /async function handleRequest\(\)[\s\S]*?await requestVision\(/);
  assert.doesNotMatch(panel, /useEffect|useLayoutEffect/);
  const calls = [];
  await requestVision((...args) => calls.push(args), data.id, view, [target]);
  assert.deepEqual(calls, [['/invoices/2/vision-proposals',
    { method: 'POST', body: { extraction_run_id: 4, revision: 'revision', fields: [field] } }]]);
});

test('Quota, timeout, denied permission and network failures have distinct messages', () => {
  assert.match(visionStatusMessage('deferred', 'rate_limit'), /giới hạn/);
  assert.match(visionStatusMessage('failed', 'timeout'), /thời gian chờ/);
  assert.match(visionStatusMessage('failed', 'network'), /kết nối/);
  assert.match(visionStatusMessage('failed', undefined, 403), /từ chối/);
});
