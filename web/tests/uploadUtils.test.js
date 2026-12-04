import test from 'node:test';
import assert from 'node:assert/strict';
import { MAX_UPLOAD_BYTES, UPLOAD_QUEUE_STAGES, invoiceStatusCounts, invoicesForApprovalStatus, uploadQueueStageState, uploadVisionMessage, validateInvoiceFile } from '../src/uploadUtils.js';

test('Vision messages distinguish provider errors, local-only uploads and completed review', () => {
  const cases = [
    [{ status: 'failed', reason: 'provider_error', http_status: 503 },
      'Google Gemini tạm thời không phản hồi. OCR đã hoàn tất, vui lòng kiểm tra dữ liệu.'],
    [{ status: 'failed', http_status: 429 }, 'Gemini đang đạt giới hạn lượt xử lý. Vui lòng kiểm tra kết quả OCR.'],
    [{ status: 'unavailable', reason: 'no_sharing_consent' }, 'Chỉ xử lý bằng OCR cục bộ.'],
    [{ status: 'unavailable', reason: 'unsupported_format' }, 'Định dạng này hiện chỉ xử lý bằng OCR cục bộ.'],
    [{ status: 'completed' }, 'Gemini đã hoàn tất đối chiếu hóa đơn.'],
    [{ status: 'completed', model: 'gemini-3.5-flash-lite' }, 'Gemini 3.5 Flash-Lite đã hoàn tất đối chiếu dự phòng hóa đơn.'],
    [{ status: 'failed', fallback_status: 'attempted' }, 'Gemini chính và model dự phòng đều thất bại. Kết quả OCR được giữ nguyên để kiểm tra thủ công.'],
    [{ status: 'deferred', fallback_status: 'blocked' }, 'Gemini dự phòng chưa chạy do giới hạn quota. Kết quả OCR được giữ nguyên; vui lòng kiểm tra thủ công.'],
    [{ reason: 'xml_no_issues' }, 'XML đã qua kiểm tra cục bộ. Không cần AI đối chiếu.'],
    [{ reason: 'pdf_transfer_disabled' }, 'Cấu hình chưa cho phép gửi PDF gốc tới Gemini.'],
    [{ reason: 'vision_admin_policy_unavailable' }, 'Không đọc được chính sách phê duyệt hoặc chính sách không hợp lệ.'],
    [{ reason: 'pdf_coverage_unconfirmed' }, 'Chưa xác nhận được đầy đủ số trang PDF. Vui lòng kiểm tra thủ công.'],
  ];
  for (const [vision, message] of cases) assert.equal(uploadVisionMessage(vision), message);
  assert.equal(uploadVisionMessage({ status: 'failed', reason: 'provider_error' }), '');
});

test('accepts supported invoice extensions case-insensitively within 20 MB', () => {
  for (const name of ['receipt.PDF', 'receipt.jpg', 'receipt.JPEG', 'receipt.png', 'receipt.xml']) {
    assert.equal(validateInvoiceFile({ name, size: 1024 }), '');
  }
  assert.equal(MAX_UPLOAD_BYTES, 20 * 1024 * 1024);
});

test('rejects unsupported, empty, and oversized files before API upload', () => {
  assert.match(validateInvoiceFile({ name: 'invoice.exe', size: 20 }), /Chỉ chấp nhận/);
  assert.match(validateInvoiceFile({ name: 'invoice.pdf', size: 0 }), /Tệp rỗng/);
  assert.match(validateInvoiceFile({ name: 'invoice.pdf', size: MAX_UPLOAD_BYTES + 1 }), /20 MB/);
  assert.match(validateInvoiceFile(null), /Chọn tệp/);
});

test('filters invoices by approval status and computes tab counts from API rows', () => {
  const invoices = [
    { id: 1, approval_status: 'draft' },
    { id: 2, approval_status: 'pending' },
    { id: 3, approval_status: 'approved' },
    { id: 4, approval_status: 'rejected' },
    { id: 5, approval_status: 'rejected' },
  ];
  assert.deepEqual(invoicesForApprovalStatus(invoices, 'all'), invoices);
  assert.deepEqual(invoicesForApprovalStatus(invoices, 'rejected').map(row => row.id), [4, 5]);
  assert.deepEqual(invoiceStatusCounts(invoices), { all: 5, draft: 1, pending: 1, approved: 1, rejected: 2 });
});

test('maps queue stages to ready, measured upload, and server processing states', () => {
  assert.deepEqual(UPLOAD_QUEUE_STAGES.map(({ id }) => id), ['upload', 'ocr', 'ai', 'validation', 'done']);
  const queued = { status: 'queued' };
  assert.equal(uploadQueueStageState(queued, 'upload'), 'pending');
  assert.equal(uploadQueueStageState(queued, 'ai'), 'pending');

  const transferring = { status: 'uploading', phase: 'transfer' };
  assert.equal(uploadQueueStageState(transferring, 'upload'), 'active');
  assert.equal(uploadQueueStageState(transferring, 'ocr'), 'pending');

  const processing = { status: 'uploading', phase: 'processing' };
  assert.equal(uploadQueueStageState(processing, 'upload'), 'complete');
  assert.equal(uploadQueueStageState(processing, 'ocr'), 'pending');
  assert.equal(uploadQueueStageState(processing, 'validation'), 'pending');

  for (const phase of ['ai', 'ai_retry', 'ai_fallback']) {
    const activeAi = { status: 'uploading', phase };
    assert.equal(uploadQueueStageState(activeAi, 'ai'), 'active');
    assert.equal(uploadQueueStageState(activeAi, 'ocr'), 'complete');
  }
});

test('marks returned completion and validation failures without claiming AI progress', () => {
  const done = { status: 'done',invoice:{id:1,validation_status:'valid',ocr:{used_pipeline:'current',llm:{status:'local_only'}}} };
  assert.equal(uploadQueueStageState(done, 'upload'), 'complete');
  assert.equal(uploadQueueStageState(done, 'ocr'), 'complete');
  assert.equal(uploadQueueStageState(done, 'validation'), 'complete');
  assert.equal(uploadQueueStageState(done, 'done'), 'complete');
  assert.equal(uploadQueueStageState(done, 'ai'), 'unavailable');

  const validationFailed = { status: 'failed', failurePhase: 'validation',invoice:{id:1,validation_status:'error',ocr:{used_pipeline:'current',reason:'validation_failed'}} };
  assert.equal(uploadQueueStageState(validationFailed, 'upload'), 'complete');
  assert.equal(uploadQueueStageState(validationFailed, 'ocr'), 'unknown');
  assert.equal(uploadQueueStageState(validationFailed, 'validation'), 'failed');

  const transferFailed = { status: 'failed', failurePhase: 'transfer' };
  assert.equal(uploadQueueStageState(transferFailed, 'upload'), 'failed');
});
