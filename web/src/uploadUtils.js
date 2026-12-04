export const MAX_UPLOAD_BYTES = 20 * 1024 * 1024;
export const UPLOAD_QUEUE_STAGES = [
  { id: 'upload', label: 'Tải lên' },
  { id: 'ocr', label: 'OCR' },
  { id: 'ai', label: 'Trích xuất AI' },
  { id: 'validation', label: 'Kiểm tra dữ liệu' },
  { id: 'done', label: 'Hoàn tất' },
];

const acceptedExtensions = new Set(['pdf', 'jpg', 'jpeg', 'png', 'xml']);

export function isInvoiceUploadResult(value) {
  const record = entry => entry != null && typeof entry === 'object' && !Array.isArray(entry);
  const records = entries => entries == null || (Array.isArray(entries) && entries.every(record));
  return record(value)
    && Number.isInteger(value.id) && value.id > 0
    && ['valid', 'needs_review', 'error'].includes(value.validation_status)
    && records(value.warnings)
    && (value.ocr == null || (record(value.ocr) && records(value.ocr.findings)
      && (value.ocr.llm == null || record(value.ocr.llm))));
}

export function uploadExtractionFailed(invoice) {
  return invoice?.ocr?.reason === 'extraction_failed' || invoice?.ocr?.used_pipeline === 'none'
    || invoice?.ocr?.findings?.some(finding => finding.code === 'EXTRACTION_FAILED');
}

export function validateInvoiceFile(file) {
  if (!file) return 'Chọn tệp hóa đơn trước khi tải lên.';
  const extension = String(file.name || '').split('.').pop().toLowerCase();
  if (!acceptedExtensions.has(extension)) return 'Chỉ chấp nhận PDF, JPG, JPEG, PNG hoặc XML.';
  if (!file.size) return 'Tệp rỗng, vui lòng chọn tệp khác.';
  if (file.size > MAX_UPLOAD_BYTES) return 'Mỗi tệp không được vượt quá 20 MB.';
  return '';
}

export function invoicesForApprovalStatus(invoices, status) {
  if (!Array.isArray(invoices)) return [];
  return status === 'all' ? invoices : invoices.filter(invoice => invoice.approval_status === status);
}

export function invoiceStatusCounts(invoices) {
  const rows = Array.isArray(invoices) ? invoices : [];
  return rows.reduce((counts, invoice) => {
    counts.all += 1;
    if (Object.hasOwn(counts, invoice.approval_status)) counts[invoice.approval_status] += 1;
    return counts;
  }, { all: 0, draft: 0, pending: 0, approved: 0, rejected: 0 });
}

export function uploadVisionMessage(vision) {
  const reason = vision?.reason;
  const configuration = {
    system_sharing_mode_mismatch: 'Backend đang dùng chế độ xác nhận từng tệp. Chưa cấu hình môi trường Upload được phép chia sẻ tự động.',
    vision_authorized_uploads_required: 'Chưa xác định được quyền chia sẻ cho lượt Upload này.',
    system_sharing_disabled: 'Chưa bật chính sách chia sẻ cấp hệ thống. Chỉ xử lý bằng OCR cục bộ.',
    vision_disabled: 'Gemini Vision chưa được bật. Kết quả cục bộ vẫn dùng được.',
    image_transfer_disabled: 'Cấu hình chưa cho phép gửi ảnh tới Gemini.',
    pdf_transfer_disabled: 'Cấu hình chưa cho phép gửi PDF gốc tới Gemini.',
    xml_review_disabled: 'Cấu hình chưa cho phép gửi mã kiểm tra XML tới Gemini.',
    document_requires_approved_scope: 'PDF và XML cần chính sách quản trị theo phạm vi được phê duyệt.',
    vision_admin_policy_disabled: 'Chính sách phê duyệt của quản trị viên chưa được bật.',
    vision_admin_policy_unavailable: 'Không đọc được chính sách phê duyệt hoặc chính sách không hợp lệ.',
    vision_admin_scope_required: 'Hóa đơn không thuộc phạm vi chia sẻ đã được quản trị viên phê duyệt.',
    vision_model_not_allowed: 'Model Gemini trong cấu hình chưa được hỗ trợ.',
    vision_api_key_missing: 'Chưa cấu hình khóa truy cập Gemini.',
    vision_free_tier_unapproved: 'Chưa xác nhận đủ điều kiện Free Tier hoặc billing.',
    vision_data_processing_unapproved: 'Chưa cấu hình phê duyệt xử lý dữ liệu.',
    image_policy_unavailable: 'Manifest phê duyệt ảnh chưa được cấu hình hoặc không đọc được.',
    image_not_approved: 'Ảnh này chưa nằm trong manifest phê duyệt.',
    decision_store_unavailable: 'Không ghi được audit. Tài liệu chưa được gửi.',
    vision_requires_exclusive_project_budget: 'Cần tắt luồng Gemini văn bản để dùng ngân sách Vision riêng.',
    vision_shared_budget_unavailable: 'Gemini Vision cần PostgreSQL để kiểm soát quota dùng chung.',
  };
  if (Object.hasOwn(configuration, reason)) return configuration[reason];
  if (vision?.reason === 'xml_no_issues') return 'XML đã qua kiểm tra cục bộ. Không cần AI đối chiếu.';
  if (vision?.reason === 'document_sharing_disabled' || vision?.reason === 'vision_document_scope_required')
    return 'Chưa được phép chia sẻ định dạng này. Kết quả cục bộ vẫn dùng được.';
  if (vision?.reason === 'manual_review_required') return 'Cần kiểm tra chứng từ thủ công.';
  if (vision?.fallback_status === 'blocked')
    return 'Gemini dự phòng chưa chạy do giới hạn quota. Kết quả OCR được giữ nguyên; vui lòng kiểm tra thủ công.';
  if (vision?.fallback_status === 'attempted' && vision?.status === 'failed')
    return 'Gemini chính và model dự phòng đều thất bại. Kết quả OCR được giữ nguyên để kiểm tra thủ công.';
  if (['pdf_coverage_unconfirmed', 'invalid_pdf_or_page_limit'].includes(vision?.reason))
    return 'Chưa xác nhận được đầy đủ số trang PDF. Vui lòng kiểm tra thủ công.';
  if (vision?.status === 'completed' && vision.model === 'gemini-3.5-flash-lite')
    return 'Gemini 3.5 Flash-Lite đã hoàn tất đối chiếu dự phòng hóa đơn.';
  if (vision?.status === 'completed') return 'Gemini đã hoàn tất đối chiếu hóa đơn.';
  if (vision?.http_status === 503) return 'Google Gemini tạm thời không phản hồi. OCR đã hoàn tất, vui lòng kiểm tra dữ liệu.';
  if (vision?.http_status === 429 || vision?.reason === 'rate_limit') return 'Gemini đang đạt giới hạn lượt xử lý. Vui lòng kiểm tra kết quả OCR.';
  if (reason === 'no_sharing_consent') return 'Chỉ xử lý bằng OCR cục bộ.';
  if (vision?.reason === 'unsupported_format') return 'Định dạng này hiện chỉ xử lý bằng OCR cục bộ.';
  return '';
}

export function uploadQueueStageState(item, stageId) {
  const invoice = item.invoice;
  const finished = ['done', 'failed'].includes(item.status);
  const hasResult = invoice?.id != null;
  const extractionFailed = uploadExtractionFailed(invoice);
  const storageFailed = invoice?.ocr?.reason === 'storage_mapping_failed';
  const isXml = invoice?.source_type === 'xml' || /\.xml$/i.test(item.file?.name || '');
  const aiPhase = ['ai', 'ai_retry', 'ai_fallback'].includes(item.phase);
  if (item.status === 'uploading' && (['ocr', 'validation'].includes(item.phase) || aiPhase)) {
    if (stageId === item.phase || stageId === 'ai' && aiPhase) return 'active';
    if (stageId === 'upload' || stageId === 'ocr' && item.phase !== 'ocr') return 'complete';
    return 'pending';
  }
  if (stageId === 'ai') {
    if (invoice?.upload_vision) {
      if (invoice.upload_vision.status === 'completed') return 'complete';
      return invoice.upload_vision.status === 'failed' ? 'failed' : 'unavailable';
    }
    const llm = invoice?.ocr?.llm;
    if (llm?.status === 'grounded_proposal') {
      if (llm.merge_status === 'accepted') return 'complete';
      if (llm.merge_status === 'no_supported_proposal') return 'review';
      return 'unknown'; // Older results do not prove merge acceptance.
    }
    if (llm?.status === 'failed') return 'failed';
    if (['unconfigured', 'local_only', 'deferred', 'input_unavailable'].includes(llm?.status)
        || (item.status === 'failed' && (item.failurePhase || item.phase) === 'transfer')) return 'unavailable';
    if (finished || llm) return 'unknown';
    return 'pending'; // The synchronous API has no live AI-stage events.
  }
  if (item.status === 'queued') return 'pending';
  if (item.status === 'uploading') {
    if (item.phase === 'transfer') return stageId === 'upload' ? 'active' : 'pending';
    if (stageId === 'upload') return 'complete';
    // Upload completion proves transfer only, not the current server stage.
    // Keep server stages pending until the synchronous response supplies evidence.
    return 'pending';
  }
  if (hasResult && finished) {
    if (stageId === 'upload') return 'complete';
    if (stageId === 'ocr') {
      if (extractionFailed) return 'failed';
      if (isXml) return invoice.ocr?.xml_review ? 'complete' : 'unavailable';
      if (invoice.ocr?.findings?.some(finding => finding.code === 'OCR_TEXT_UNAVAILABLE')
          || invoice.ocr?.truncated || invoice.warnings?.some(warning => warning.rule === 'EXTRACTION-COVERAGE')) return 'review';
      return invoice.ocr?.used_pipeline && (invoice.validation_status !== 'error' || storageFailed) ? 'complete' : 'unknown';
    }
    if (stageId === 'validation') {
      if (extractionFailed || storageFailed) return 'unavailable';
      if (invoice.upload_vision?.status === 'completed') return 'review';
      if (invoice.validation_status === 'valid') return 'complete';
      if (invoice.validation_status === 'needs_review') return 'review';
      if (invoice.validation_status === 'error') return 'failed';
      return 'unknown';
    }
    // Finished describes the end of processing, never document verification.
    if (stageId === 'done') return extractionFailed || invoice.validation_status === 'error' ? 'failed' : 'complete';
  }
  if (item.status === 'failed') {
    const failurePhase = item.failurePhase || item.phase;
    if (stageId === 'done') return 'failed';
    if (failurePhase === 'processing') {
      if (stageId === 'upload') return 'complete';
      return 'unknown'; // A lost response cannot locate the failed server stage.
    } else if (failurePhase === 'ocr') {
      if (stageId === 'upload') return 'complete';
      if (stageId === 'ocr') return 'failed';
    } else if (failurePhase === 'transfer') return stageId === 'upload' ? 'failed' : 'unavailable';
  }
  return 'pending';
}
