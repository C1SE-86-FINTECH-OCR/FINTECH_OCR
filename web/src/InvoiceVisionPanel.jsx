import React, { useRef, useState } from 'react';
import { api } from './api.js';
import { canRetryVision, visionCells, visionNewRows, visionStatusMessage } from './invoiceVision.js';

const labels = {
  seller_name: 'Tên nhà cung cấp', invoice_number: 'Mã hóa đơn', invoice_date: 'Ngày lập',
  buyer_name: 'Tên người mua', seller_tax_code: 'MST người bán', buyer_tax_code: 'MST người mua',
  seller_address: 'Địa chỉ người bán', buyer_address: 'Địa chỉ người mua', invoice_symbol: 'Ký hiệu hóa đơn',
  subtotal: 'Tiền trước thuế', discount_amount: 'Chiết khấu', vat_rate: 'Thuế suất VAT', vat_amount: 'Tiền VAT',
  total_amount: 'Tổng thanh toán', description: 'Tên hàng', unit: 'Đơn vị tính',
  quantity: 'Số lượng', unit_price: 'Đơn giá', amount: 'Thành tiền',
};
const warningLabels = {
  line_arithmetic_conflict: 'Có dòng hàng có số lượng × đơn giá khác thành tiền.',
  vat_arithmetic_conflict: 'Thuế suất và tiền VAT chưa khớp với tiền trước thuế.',
  total_arithmetic_conflict: 'Tổng thanh toán chưa khớp với tiền trước thuế, VAT và chiết khấu.',
};
const xmlIssueLabels = {
  xml_structure: 'Cấu trúc hóa đơn XML chưa phù hợp',
  xml_missing_header: 'Thiếu số hóa đơn, ngày lập hoặc tên người bán',
  xml_tax_identity: 'Kiểm tra mã số thuế',
  xml_missing_total: 'Thiếu tổng thanh toán',
  xml_incomplete_lines: 'Kiểm tra dòng hàng bị thiếu',
  xml_line_arithmetic: 'Số lượng, đơn giá và thành tiền chưa khớp',
  xml_total_arithmetic: 'Tổng thanh toán chưa khớp',
  xml_vat_mismatch: 'Thuế suất và tiền VAT chưa khớp',
};

export default function InvoiceVisionPanel({ data, targets, busy, canEdit, selectedFields, canStage, onStage }) {
  const view = data.vision_assistance;
  const [ignored, setIgnored] = useState([]);
  const [retryResult, setRetryResult] = useState(null);
  const [retryMessage, setRetryMessage] = useState('');
  const [retrying, setRetrying] = useState(false);
  const retryLock = useRef(false);
  const response = retryResult ?? view?.latest;
  const cells = visionCells(view, targets, response);
  const newRows = visionNewRows(view, response);
  const reviewStatus = view?.review_status;
  const showRetry = canRetryVision(view, response, canEdit);

  async function retry() {
    if (retryLock.current || busy || !showRetry) return;
    retryLock.current = true;
    setRetrying(true);
    setRetryMessage('');
    try {
      const result = await api(`/invoices/${data.id}/vision-proposals`, { method: 'POST', body: {
        mode: 'review', extraction_run_id: view.extraction_run_id, revision: view.revision,
        retry_request_key: response.request_key,
      } });
      if (result.request_key) {
        setIgnored([]);
        setRetryResult(result);
      } else {
        setRetryMessage(visionStatusMessage(result.status, result.reason, result.http_status, false,
          result.fallback_status));
      }
    } catch (error) {
      setRetryMessage(visionStatusMessage('failed', error.code === 'network_error' ? 'network' : error.message,
        error.status));
    } finally {
      retryLock.current = false;
      setRetrying(false);
    }
  }

  const xml = data.ocr?.xml_review;
  if (!response && !xml) return null;
  return <section className="panel invoice-vision-panel" aria-labelledby="invoice-vision-title">
    <h3 id="invoice-vision-title">Kiểm tra dữ liệu và đề xuất</h3>
    <p role="status">{retrying ? 'Đang thử lại AI…'
      : retryMessage || (response ? visionStatusMessage(response.status, response.reason, response.http_status,
        !retryResult, response.fallback_status)
        : 'XML đã được kiểm tra bằng parser cục bộ.')}</p>
    {response?.status === 'in_progress' && response.stage === 'primary_retry'
      && <p>Gemini 3.1 Flash-Lite đang thử lại sau lỗi tạm thời.</p>}
    {response?.stage === 'model_fallback' && response.status === 'in_progress'
      && <p>Gemini 3.1 chưa xử lý được. Đang chuyển lượt này sang Gemini 3.5 Flash-Lite.</p>}
    {response?.status === 'completed' && response.model === 'gemini-3.5-flash-lite'
      && <p>Gemini 3.5 Flash-Lite đã hoàn tất đề xuất dự phòng. Hãy kiểm tra từng trường trước khi áp dụng.</p>}
    {response?.status === 'completed' && response.mode === 'review'
      && !cells.length && !newRows.length
      && <p>AI đã xử lý xong nhưng chưa có đề xuất đủ bằng chứng. Hãy kiểm tra chứng từ thủ công.</p>}
    {xml?.signature === 'present_unverified' && <p>Phát hiện chữ ký điện tử. Chữ ký chưa được xác minh.</p>}
    {xml?.issues?.length > 0 && <ul>{xml.issues.map(issue => <li key={issue}>{xmlIssueLabels[issue]}</li>)}</ul>}
    {response?.proposal?.xml_checks?.length > 0 && <p>Gemini đã xem xét {response.proposal.xml_checks.length} mã kiểm tra XML. Dữ liệu XML giữ nguyên.</p>}
    {response?.proposal?.reviewed_pages && <p>Gemini báo đã đối chiếu {response.proposal.reviewed_pages.length} trang PDF.</p>}
    {showRetry && <div className="invoice-vision-request">
      <button type="button" className="btn btn-outline" onClick={retry} disabled={busy || retrying}>Thử lại AI</button>
    </div>}
    {response?.mode === 'review' && reviewStatus === 'available' && response.revision === view?.revision
      && response.proposal?.warnings?.map(warning => <p role="alert" key={warning}>{warningLabels[warning]} Hãy đối chiếu lại ảnh.</p>)}
    {cells.filter(cell => !ignored.includes(cell.field)).map(cell => {
      const source = cell.line_no === null ? data : data.items.find(item => item.line_no === cell.line_no);
      const current = source?.exact_values?.[cell.key] ?? source?.[cell.key];
      const chosen = selectedFields.includes(cell.field);
      const label = labels[cell.key];
      return <article className="invoice-vision-cell" key={cell.field}>
        <h4>{cell.line_no === null ? label : `Dòng ${cell.line_no} · ${label}`}</h4>
        <p>{response.mode === 'review' ? (current === '' || current == null ? 'Gemini tìm thấy giá trị OCR bỏ sót.' : 'Kết quả Gemini khác OCR.')
          : cell.evidence_state === 'conflict' ? 'Các lượt OCR cho kết quả mâu thuẫn.' : 'OCR chưa đọc rõ ô này.'}</p>
        <dl className="invoice-vision-comparison">
          <div><dt>OCR hiện tại</dt><dd>{current === '' || current == null ? 'Chưa đọc được' : current}</dd></div>
          <div><dt>Gemini đề xuất</dt><dd>{cell.value}</dd></div>
        </dl>
        <p><strong>Bằng chứng Gemini đọc được{cell.sourcePage ? ` · Trang ${cell.sourcePage}` : ''}</strong><br />{cell.evidence}</p>
        <div className="invoice-vision-actions">
          <button type="button" className="btn btn-primary btn-small" disabled={busy || chosen || !canStage(response, cell.field)}
            onClick={() => onStage(response, cell.field)}>{chosen ? 'Đã chọn · Chưa lưu' : 'Dùng đề xuất'}</button>
          {!chosen && <button type="button" className="btn btn-muted btn-small" onClick={() => setIgnored(current => [...current, cell.field])}>Bỏ qua</button>}
        </div>
      </article>;
    })}
    {newRows.filter(row => !ignored.includes(row.field)).map(row => {
      const chosen = selectedFields.includes(row.field);
      return <article className="invoice-vision-cell" key={row.field}>
        <h4>Dòng bổ sung · vị trí {row.position}{row.source_page ? ` · Trang ${row.source_page}` : ' trên ảnh'}</h4>
        <p>OCR hiện tại chưa có dòng này.</p>
        <dl>{Object.entries(row.values).map(([key, value]) => <React.Fragment key={key}>
          <dt>{labels[key]}</dt><dd>{value ?? 'Chưa có bằng chứng'}{row.evidence?.[key] && <small> · {row.evidence[key]}</small>}</dd>
        </React.Fragment>)}</dl>
        <button type="button" className="btn btn-primary btn-small" disabled={busy || chosen || !canStage(response, row.field)}
          onClick={() => onStage(response, row.field)}>{chosen ? 'Đã chọn · Chưa lưu' : 'Dùng dòng đề xuất'}</button>
        {!chosen && <button type="button" className="btn btn-muted btn-small"
          onClick={() => setIgnored(current => [...current, row.field])}>Bỏ qua</button>}
      </article>;
    })}
    {response?.mode === 'review' && reviewStatus === 'available' && response.revision === view?.revision
      && response.proposal?.unresolved?.map(({ field, state }) => {
        const match = /^items\[(\d+)\]\.(.+)$/.exec(field);
        const label = match ? `Dòng ${match[1]} · ${labels[match[2]]}` : labels[field];
        return <p key={field}>{label} · {{ not_observed: 'Không thấy trên ảnh', not_applicable: 'Không áp dụng',
          unreadable: 'Không đủ bằng chứng để đọc' }[state]}</p>;
      })}
  </section>;
}
