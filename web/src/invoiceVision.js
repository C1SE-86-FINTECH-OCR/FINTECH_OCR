const documentFields = new Set(['seller_name', 'invoice_number', 'invoice_date', 'total_amount']);
const reviewFields = new Set([...documentFields, 'subtotal', 'discount_amount', 'vat_rate', 'vat_amount',
  'buyer_name', 'seller_tax_code', 'buyer_tax_code', 'seller_address', 'buyer_address', 'invoice_symbol']);
const itemField = /^items\[([1-9]\d{0,5})\]\.(description|unit|quantity|unit_price|amount)$/;
const rowField = /^new_items\[[1-9]\d{0,2}\]$/;

export function isVisionImage(data) {
  return Boolean(data?.vision_assistance || data?.ocr?.xml_review || /\.(jpe?g|png|pdf)$/i.test(data?.filename ?? ''));
}

export function visionTargets(data, user, canEdit) {
  const view = data?.vision_assistance;
  if (!canEdit || user?.role !== 'employee' || view?.version !== 1
      || data.extraction_state?.status !== 'completed'
      || view.extraction_run_id !== data.extraction_state.run_id) return [];
  return (view.targets ?? []).filter(target => {
    if (documentFields.has(target.field)) return target.line_no === null && target.item_id === null;
    const match = itemField.exec(target.field);
    return match && Number(match[1]) === target.line_no && target.item_id != null
      && data.items?.some(item => item.id === target.item_id && item.line_no === target.line_no);
  }).slice(0, 20);
}

export function visionCells(view, targets, response) {
  const review = response?.mode === 'review';
  if ((review ? view?.review_status : view?.status) !== 'available'
      || response?.status !== 'completed' || response.version !== 1
      || response.extraction_run_id !== view.extraction_run_id || response.revision !== view.revision
      || !response.request_key) return [];
  const allowed = new Map(targets.map(target => [target.field, target]));
  return (response.proposal?.cells ?? []).flatMap(cell => {
    const match = itemField.exec(cell.field);
    const target = review ? (reviewFields.has(cell.field) ? { field: cell.field, line_no: null }
      : match ? { field: cell.field, line_no: Number(match[1]) } : null) : allowed.get(cell.field);
    const value = cell.value?.value?.trim();
    if (!target || !value || !cell.value?.evidence?.trim()) return [];
    return [{ ...target, key: target.field.split('.').at(-1), value,
      applyValue: cell.normalized_value ?? value, evidence: cell.value.evidence, sourcePage: cell.source_page }];
  });
}

export function visionNewRows(view, response) {
  if (response?.mode !== 'review' || response.status !== 'completed' || response.version !== 1
      || view?.review_status !== 'available' || response.extraction_run_id !== view.extraction_run_id
      || response.revision !== view.revision || !response.request_key) return [];
  return (response.proposal?.new_rows ?? []).filter(row => rowField.test(row.field) && row.values?.description);
}

export function sameVisionRows(form, data) {
  return !!form && form.items.length === data?.items?.length
    && form.items.every((item, index) => item.id === data.items[index].id
      && item.line_no === data.items[index].line_no);
}

export function stageVisionCell(form, data, targets, response, field) {
  const review = response?.mode === 'review';
  if (!(review ? sameReviewRows(form, data) : sameVisionRows(form, data))) return null;
  if (review && rowField.test(field)) {
    const row = visionNewRows(data.vision_assistance, response).find(entry => entry.field === field);
    if (!row || form.items.some(item => item.id === field)) return null;
    const item = Object.fromEntries(Object.entries(row.values).map(([key, value]) => [key, value ?? '']));
    return { ...form, items: [...form.items, { ...item, id: field }] };
  }
  const cell = visionCells(data.vision_assistance, targets, response).find(entry => entry.field === field);
  if (!cell) return null;
  if ((review ? reviewFields : documentFields).has(field)) {
    const original = data.exact_values?.[field] ?? data[field] ?? '';
    if (review && !['upload', 'retry'].includes(response.origin) && original !== '') return null;
    if (String(form[field] ?? '') !== String(original) || String(original) === cell.applyValue) return null;
    return { ...form, [field]: cell.applyValue };
  }
  const index = form.items.findIndex(item => (review || item.id === cell.item_id) && item.line_no === cell.line_no);
  if (index < 0) return null;
  const original = data.items[index].exact_values?.[cell.key] ?? data.items[index][cell.key] ?? '';
  if (review && !['upload', 'retry'].includes(response.origin) && original !== '') return null;
  if (String(form.items[index][cell.key] ?? '') !== String(original) || String(original) === cell.applyValue) return null;
  return { ...form, items: form.items.map((item, row) => row === index ? { ...item, [cell.key]: cell.applyValue } : item) };
}

function sameReviewRows(form, data) {
  if (!form || !data?.items || form.items.length < data.items.length) return false;
  return sameVisionRows({ items: form.items.slice(0, data.items.length) }, data)
    && form.items.slice(data.items.length).every(item => rowField.test(item.id));
}

export function canSaveVisionSelection(selection, view, form, data) {
  if (selection.mode === 'review') {
    return view?.review_status === 'available' && selection.revision === view.revision && sameReviewRows(form, data)
      && form.items.slice(data.items.length).every(item => selection.fields.includes(item.id));
  }
  return view?.status === 'available' && selection.revision === view.revision && sameVisionRows(form, data);
}

export function visionStatusMessage(status, reason, httpStatus, previous = false, fallbackStatus = null) {
  if (status === 'failed' && fallbackStatus === 'attempted')
    return 'Gemini chính và model dự phòng đều thất bại. Kết quả OCR được giữ nguyên để kiểm tra thủ công.';
  if (status === 'deferred' && fallbackStatus === 'blocked')
    return 'Gemini dự phòng chưa chạy do giới hạn quota. Kết quả OCR được giữ nguyên; vui lòng kiểm tra thủ công.';
  if (status === 'failed' && httpStatus === 503) return 'Google Gemini tạm thời không phản hồi. Bạn vẫn có thể kiểm tra kết quả OCR.';
  if (reason === 'no_readable_proposal') return 'AI chưa đọc được giá trị có đủ bằng chứng.';
  if (status === 'processing' || status === 'in_progress' || reason === 'request_in_progress') return 'Đang xử lý yêu cầu đọc lại.';
  if (status === 'completed') return 'Đã có đề xuất. Hãy đối chiếu với ảnh chứng từ trước khi chọn.';
  if (reason === 'rate_limit' || httpStatus === 429) return 'Đã đến giới hạn lượt đọc AI. Vui lòng thử lại sau. Bạn vẫn có thể nhập và lưu hóa đơn thủ công.';
  if (reason === 'project_busy') return 'Gemini đang xử lý yêu cầu khác. Bạn có thể thử lại sau hoặc tiếp tục xử lý hóa đơn thủ công.';
  if (reason === 'timeout') return 'Gemini phản hồi quá thời gian chờ.';
  if (reason === 'network') return 'Không kết nối được dịch vụ đọc lại. Hãy kiểm tra kết nối và tải lại kết quả.';
  if (reason === 'provider_network_error') return 'Backend không kết nối được với Google Gemini.';
  if (reason === 'provider_invalid_request') return 'Google Gemini từ chối yêu cầu đọc lại do tham số không hợp lệ (HTTP 400).';
  if (reason === 'provider_access_denied') return 'Google Gemini từ chối quyền truy cập. Hãy liên hệ quản trị viên để kiểm tra project và model.';
  if (status === 'configuration_unapproved' || ['configuration_unapproved', 'image_transfer_disabled'].includes(reason))
    return 'Gemini Vision chưa được cấu hình hoặc chưa được bật quyền gửi ảnh.';
  if (status === 'failed' && reason === 'provider_error') return previous
    ? 'Lần đọc lại bằng Gemini trước đó thất bại.'
    : 'Lần đọc lại bằng Gemini thất bại.';
  if (reason === 'dispatch_unconfirmed') return 'Chưa xác nhận được kết quả của lượt gửi này.';
  if (status === 'admin_scope_required' || reason === 'vision_admin_scope_required')
    return 'Hóa đơn chưa thuộc phạm vi gửi ảnh được tổ chức phê duyệt.';
  if (reason === 'vision_image_consent_required') return 'Bạn cần xác nhận gửi ảnh tới Google trước khi yêu cầu.';
  if (reason === 'vision_sharing_authority_required') return 'Bạn cần xác nhận quyền chia sẻ và nội dung ảnh trước khi gửi.';
  if (reason === 'decision_store_unavailable') return 'Không lưu được quyết định phê duyệt. Ảnh chưa được gửi.';
  if (httpStatus === 409 || status === 'stale') return 'Dữ liệu đã thay đổi. Hãy tải lại hóa đơn để đối chiếu.';
  if (status === 'image_not_approved' || httpStatus === 401 || httpStatus === 403) return 'Yêu cầu bị từ chối. Kiểm tra quyền truy cập và phê duyệt gửi ảnh.';
  if (status === 'source_unavailable') return 'Ảnh gốc chưa sẵn sàng để gửi.';
  if (status === 'disabled' || httpStatus === 503) return 'Tính năng đọc lại bằng AI hiện chưa khả dụng.';
  return 'Chưa nhận được đề xuất hợp lệ.';
}

export function canRetryVision(view, attempt, canEdit) {
  return canEdit && view?.review_status === 'available' && attempt?.mode === 'review'
    && attempt.can_retry !== false
    && attempt.status === 'failed' && Boolean(attempt.request_key) && attempt.revision === view.revision
    && attempt.extraction_run_id === view.extraction_run_id
    && (attempt.http_status === 503 || attempt.reason === 'timeout'
      || (attempt.reason === 'out_of_scope' && attempt.can_retry === true)
      || attempt.can_retry === true);
}
