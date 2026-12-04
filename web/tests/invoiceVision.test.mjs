import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { canRetryVision, canSaveVisionSelection, stageVisionCell, visionCells, visionStatusMessage, visionTargets } from '../src/invoiceVision.js';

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

test('Legacy out-of-scope review can retry only when explicitly allowed by the backend', () => {
  const review = { ...view, review_status: 'available' };
  const failure = { ...response, mode: 'review', status: 'failed', reason: 'out_of_scope' };
  assert.equal(canRetryVision(review, failure, true), false);
  assert.equal(canRetryVision(review, { ...failure, can_retry: true }, true), true);
  assert.equal(canRetryVision(review, { ...failure, can_retry: false }, true), false);
  assert.equal(canRetryVision(review, { ...failure, can_retry: true, revision: 'stale' }, true), false);
  assert.equal(canRetryVision(review, { ...failure, can_retry: true }, false), false);
});

test('statusless response-stream failure can use the backend retry decision; nonretryable latest attempt cannot', () => {
  const review = { ...view, review_status: 'available' };
  const base = { ...response, mode: 'review', status: 'failed', reason: 'provider_error',
    transport_stage: 'response_stream', can_retry: true };
  assert.equal(canRetryVision(review, base, true), true);
  assert.equal(canRetryVision(review, { ...base, can_retry: false }, true), false);
  assert.equal(canRetryVision(review, { ...base, http_status: 429, can_retry: false }, true), false);
  assert.equal(visionStatusMessage('failed', 'provider_error', null, false, 'attempted'),
    'Gemini chính và model dự phòng đều thất bại. Kết quả OCR được giữ nguyên để kiểm tra thủ công.');
  assert.equal(visionStatusMessage('deferred', 'rate_limit', null, false, 'blocked'),
    'Gemini dự phòng chưa chạy do giới hạn quota. Kết quả OCR được giữ nguyên; vui lòng kiểm tra thủ công.');
});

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

test('A printed total is shown as read and only its normalized value enters the draft', () => {
  const field = 'total_amount';
  const target = { field, line_no: null, item_id: null };
  const invoice = { ...data, total_amount: null, vision_assistance: { ...view, targets: [target] } };
  const proposal = { ...response, proposal: { cells: [{ field, normalized_value: '190000',
    value: { value: '190.000', evidence: 'Thanh toán: 190.000' } }] } };
  const draft = { total_amount: '', items: [item] };
  assert.deepEqual(visionTargets(invoice, employee, true), [target]);
  assert.equal(visionCells(invoice.vision_assistance, [target], proposal)[0].value, '190.000');
  assert.deepEqual(stageVisionCell(draft, invoice, [target], proposal, field), { ...draft, total_amount: '190000' });
  assert.equal(stageVisionCell({ ...draft, total_amount: '20' }, invoice, [target], proposal, field), null);
  assert.equal(draft.total_amount, '');
});

test('Upload and eligible detail retry leave sharing authorization to the Backend', () => {
  const panel = readFileSync(new URL('../src/InvoiceVisionPanel.jsx', import.meta.url), 'utf8');
  const upload = readFileSync(new URL('../src/UploadPage.jsx', import.meta.url), 'utf8');
  assert.doesNotMatch(panel, /Yêu cầu Gemini/);
  assert.match(panel, /showRetry &&/);
  assert.match(panel, /retry_request_key: response.request_key/);
  assert.match(panel, /retryLock.current \|\| busy \|\| !showRetry/);
  assert.match(panel, /Kiểm tra dữ liệu và đề xuất/);
  assert.doesNotMatch(upload, /vision_sharing_terms|vision_sharing_scope|shareImage/);
  assert.doesNotMatch(panel, /image_transfer_confirmed|sharing_terms_version/);
});

test('A review with no OCR targets stages an evidenced new row once', () => {
  const invoice = { ...data, vision_assistance: { ...view, review_status: 'available', targets: [] } };
  const proposal = { ...response, mode: 'review', proposal: { new_rows: [{ field: 'new_items[2]',
    position: 2, values: { description: 'Trà', quantity: '1', unit: null, unit_price: null, amount: null } }] } };
  const draft = { items: [item] };
  assert.deepEqual(visionTargets(invoice, employee, true), []);
  const staged = stageVisionCell(draft, invoice, [], proposal, 'new_items[2]');
  assert.equal(staged.items[1].description, 'Trà');
  assert.equal(staged.items[1].unit, '');
  assert.equal(stageVisionCell(staged, invoice, [], proposal, 'new_items[2]'), null);
  assert.equal(draft.items.length, 1);
});

test('Quota, timeout, denied permission and network failures have distinct messages', () => {
  assert.match(visionStatusMessage('deferred', 'rate_limit'), /giới hạn/);
  assert.match(visionStatusMessage('deferred', 'rate_limit'), /thủ công/);
  assert.match(visionStatusMessage('deferred', 'project_busy'), /thử lại sau/);
  assert.match(visionStatusMessage('failed', 'timeout'), /thời gian chờ/);
  assert.match(visionStatusMessage('failed', 'network'), /kết nối/);
  assert.match(visionStatusMessage('failed', undefined, 403), /từ chối/);
  assert.match(visionStatusMessage('configuration_unapproved'), /chưa được cấu hình/);
  assert.match(visionStatusMessage('admin_scope_required'), /tổ chức phê duyệt/);
  assert.match(visionStatusMessage('failed', 'provider_invalid_request'), /HTTP 400/);
  assert.match(visionStatusMessage('failed', 'provider_access_denied'), /Google Gemini từ chối quyền/);
  assert.match(visionStatusMessage('failed', 'provider_network_error'), /Backend không kết nối được với Google/);
});
