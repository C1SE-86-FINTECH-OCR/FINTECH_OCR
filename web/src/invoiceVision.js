export function visionTargets(data, user, canEdit) {
  const view = data?.vision_assistance;
  if (!canEdit || user?.role !== 'employee' || view?.version !== 1
      || data.document_type !== 'bill' || data.extraction_state?.status !== 'completed'
      || view.extraction_run_id !== data.extraction_state.run_id) return [];
  return (view.targets ?? []).filter(target => {
    const match = /^items\[([1-9]\d*)\]\.(description|unit)$/.exec(target.field);
    return match && Number(match[1]) === target.line_no && target.item_id != null
      && data.items?.some(item => item.id === target.item_id && item.line_no === target.line_no);
  }).slice(0, 20);
}

export function visionCells(view, targets, response) {
  if (view?.status !== 'available' || response?.status !== 'completed' || response.version !== 1
      || response.extraction_run_id !== view.extraction_run_id || response.revision !== view.revision
      || !response.request_key) return [];
  const allowed = new Map(targets.map(target => [target.field, target]));
  return (response.proposal?.cells ?? []).flatMap(cell => {
    const target = allowed.get(cell.field);
    const value = cell.value?.value?.trim();
    if (!target || !value || !cell.value?.evidence?.trim()) return [];
    return [{ ...target, key: target.field.split('.').at(-1), value, evidence: cell.value.evidence }];
  });
}

export function sameVisionRows(form, data) {
  return !!form && form.items.length === data?.items?.length
    && form.items.every((item, index) => item.id === data.items[index].id
      && item.line_no === data.items[index].line_no);
}

export function stageVisionCell(form, data, targets, response, field) {
  if (!sameVisionRows(form, data)) return null;
  const cell = visionCells(data.vision_assistance, targets, response).find(entry => entry.field === field);
  if (!cell) return null;
  const index = form.items.findIndex(item => item.id === cell.item_id && item.line_no === cell.line_no);
  if (index < 0 || String(form.items[index][cell.key] ?? '') !== String(data.items[index][cell.key] ?? '')
      || form.items[index][cell.key] === cell.value) return null;
  return { ...form, items: form.items.map((item, row) => row === index ? { ...item, [cell.key]: cell.value } : item) };
}

export function canSaveVisionSelection(selection, view, form, data) {
  return view?.status === 'available' && selection.revision === view.revision && sameVisionRows(form, data);
}

export function visionStatusMessage(status, reason, httpStatus, previous = false) {
  if (status === 'processing' || status === 'in_progress' || reason === 'request_in_progress') return 'Đang xử lý yêu cầu đọc lại.';
  if (status === 'completed') return 'Đã có đề xuất. Hãy đối chiếu với ảnh chứng từ trước khi chọn.';
  if (reason === 'rate_limit' || httpStatus === 429) return 'Đã đến giới hạn lượt đọc AI. Vui lòng thử lại sau.';
  if (reason === 'timeout') return 'Gemini phản hồi quá thời gian chờ.';
  if (reason === 'network') return 'Không kết nối được dịch vụ đọc lại. Hãy kiểm tra kết nối và tải lại kết quả.';
  if (status === 'failed' && reason === 'provider_error') return previous
    ? 'Lần đọc lại bằng Gemini trước đó thất bại.'
    : 'Lần đọc lại bằng Gemini thất bại.';
  if (reason === 'no_readable_proposal') return 'AI chưa đọc được giá trị có đủ bằng chứng.';
  if (reason === 'dispatch_unconfirmed') return 'Chưa xác nhận được kết quả của lượt gửi này.';
  if (httpStatus === 409 || status === 'stale') return 'Dữ liệu đã thay đổi. Hãy tải lại hóa đơn để đối chiếu.';
  if (status === 'image_not_approved' || httpStatus === 401 || httpStatus === 403) return 'Yêu cầu bị từ chối. Kiểm tra quyền truy cập và phê duyệt gửi ảnh.';
  if (status === 'source_unavailable') return 'Ảnh gốc chưa sẵn sàng để gửi.';
  if (status === 'disabled' || httpStatus === 503) return 'Tính năng đọc lại bằng AI hiện chưa khả dụng.';
  return 'Chưa nhận được đề xuất hợp lệ.';
}

export function requestVision(api, invoiceId, view, targets) {
  return api(`/invoices/${invoiceId}/vision-proposals`, { method: 'POST', body: {
    extraction_run_id: view.extraction_run_id,
    revision: view.revision,
    fields: targets.map(target => target.field),
  } });
}
