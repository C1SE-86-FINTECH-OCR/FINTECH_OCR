import React, { useRef, useState } from 'react';
import { api } from './api.js';
import { requestVision, visionCells, visionStatusMessage } from './invoiceVision.js';

export default function InvoiceVisionPanel({ data, targets, busy, selectedFields, canStage, onStage, reload }) {
  const view = data.vision_assistance;
  const [result, setResult] = useState(null);
  const [ignored, setIgnored] = useState([]);
  const requesting = useRef(false);
  const response = result ?? view.latest;
  const cells = visionCells(view, targets, response);
  const waiting = response?.status === 'in_progress' || response?.reason === 'request_in_progress';
  const processing = response?.status === 'processing';

  async function handleRequest() {
    if (requesting.current || busy || view.status !== 'available' || waiting || !targets.length) return;
    requesting.current = true;
    setIgnored([]);
    setResult({ status: 'processing' });
    try {
      setResult(await requestVision(api, data.id, view, targets));
    } catch (error) {
      setResult({ status: 'failed', reason: error.code === 'network_error' ? 'network' : undefined, httpStatus: error.status });
    } finally {
      requesting.current = false;
    }
  }

  return <section className="panel invoice-vision-panel" aria-labelledby="invoice-vision-title">
    <div className="invoice-vision-heading">
      <h3 id="invoice-vision-title">Hỗ trợ đọc lại bằng AI</h3>
      {view.status === 'available' && !cells.length && (waiting
        ? <button type="button" className="btn btn-outline" disabled={busy} onClick={() => { setResult(null); reload(); }}>Cập nhật trạng thái</button>
        : <button type="button" className="btn btn-outline" disabled={busy || processing} onClick={handleRequest}>Yêu cầu Gemini đọc lại</button>)}
    </div>
    <p role="status">{view.status !== 'available' ? visionStatusMessage(view.status)
      : response ? visionStatusMessage(response.status, response.reason, response.httpStatus, result === null || response.reused === true)
        : `Có ${targets.length} ô cần đọc lại. Khi bạn yêu cầu, hệ thống sẽ gửi ảnh gốc đã được phê duyệt.`}</p>
    {cells.filter(cell => !ignored.includes(cell.field)).map(cell => {
      const current = data.items.find(item => item.id === cell.item_id)?.[cell.key];
      const chosen = selectedFields.includes(cell.field);
      return <article className="invoice-vision-cell" key={cell.field}>
        <h4>Dòng {cell.line_no} · {cell.key === 'unit' ? 'Đơn vị tính' : 'Tên hàng'}</h4>
        <p>{cell.evidence_state === 'conflict' ? 'Các lượt OCR cho kết quả mâu thuẫn.' : 'OCR chưa đọc rõ ô này.'}</p>
        <dl className="invoice-vision-comparison">
          <div><dt>OCR hiện tại</dt><dd>{current || 'Chưa đọc được'}</dd></div>
          <div><dt>Gemini đề xuất</dt><dd>{cell.value}</dd></div>
        </dl>
        <p><strong>Bằng chứng Gemini đọc được</strong><br />{cell.evidence}</p>
        <div className="invoice-vision-actions">
          <button type="button" className="btn btn-primary btn-small" disabled={busy || chosen || !canStage(response, cell.field)}
            onClick={() => onStage(response, cell.field)}>{chosen ? 'Đã chọn · Chưa lưu' : 'Dùng đề xuất'}</button>
          {!chosen && <button type="button" className="btn btn-muted btn-small" onClick={() => setIgnored(current => [...current, cell.field])}>Bỏ qua</button>}
        </div>
      </article>;
    })}
  </section>;
}
