import React, { useState } from 'react';
import { api } from './api';
import { isSafeHttpUrl } from './lookupUtils.js';

const fields = {
  lookup_code: 'Mã tra cứu', tax_authority_code: 'Mã cơ quan thuế', invoice_template: 'Ký hiệu mẫu số',
  seller_tax_code: 'MST người bán', invoice_type: 'Loại hóa đơn', invoice_symbol: 'Ký hiệu hóa đơn',
  invoice_number: 'Số hóa đơn', invoice_date: 'Ngày lập', vat_amount: 'Tiền thuế', total_amount: 'Tổng thanh toán',
};
const sourceLabel = { xml: 'XML', gemini: 'Gemini · cần đối chiếu', qr: 'QR', pdf_link: 'Liên kết PDF' };
const editableFields = ['lookup_code', 'tax_authority_code', 'invoice_template', 'invoice_type'];
const portalMarks = { tax: 'THUẾ', viettel: 'viettel', vnpt: 'VNPT', misa: 'MISA', fpt: 'FPT', asia: 'ASIA' };

function initialSelection(candidates, confirmations, portals) {
  const confirmed = confirmations.at(-1);
  const known = candidates.verification_url.filter(entry => entry.open_url);
  const providerIds = new Set(known.map(entry => entry.provider_id));
  const names = portals.filter(portal => candidates.provider_name.some(entry => entry.value === portal.name));
  const confirmedPortal = portals.find(portal => portal.id === confirmed?.provider_id);
  const confirmedUrl = confirmedPortal && (confirmed.verification_url === confirmedPortal.url
    || known.some(entry => entry.provider_id === confirmedPortal.id && entry.open_url === confirmed.verification_url));
  const preferred = key => {
    const xml = candidates[key].filter(entry => entry.source === 'xml');
    const local = candidates[key].filter(entry => entry.source !== 'gemini');
    const options = xml.length ? xml : local.length ? local : candidates[key];
    return options.length === 1 ? options[0].value : '';
  };
  return {
    provider_id: confirmed?.provider_id ?? (providerIds.size === 1 ? known[0].provider_id
      : !providerIds.size && names.length === 1 ? names[0].id : ''),
    verification_url: confirmedPortal ? (confirmedUrl ? confirmed.verification_url : '')
      : (known.length === 1 ? known[0].open_url : ''),
    ...Object.fromEntries(editableFields.map(key => [key, confirmed?.[key]
      ?? preferred(key)])),
  };
}

export default function InvoiceLookupPanel({ invoice }) {
  const view = invoice.invoice_lookup;
  const candidates = view?.candidates;
  const [history, setHistory] = useState(view?.confirmations ?? []);
  const [selection, setSelection] = useState(() => candidates ? initialSelection(candidates, history, view.portals) : {});
  const [message, setMessage] = useState('');
  const [saving, setSaving] = useState(false);
  const [manualPackage, setManualPackage] = useState('');
  const [manualWebsite, setManualWebsite] = useState('');
  if (!view || !candidates) return null;
  const portal = view.portals.find(entry => entry.id === selection.provider_id);
  const urls = [...new Set(candidates.verification_url.filter(entry => entry.provider_id === portal?.id && entry.open_url)
    .map(entry => entry.open_url))];
  const url = selection.verification_url || portal?.url;
  const manualUrl = manualWebsite.trim();
  const canOpenManual = /^https:\/\//i.test(manualUrl) && !/[\s\\\x00-\x1f\x7f]/u.test(manualUrl)
    && isSafeHttpUrl(manualUrl);
  const set = (key, value) => {
    setSelection(current => ({ ...current, [key]: value }));
    setManualPackage('');
  };
  const copy = async value => {
    try { await navigator.clipboard.writeText(value); setMessage('Đã sao chép thông tin.'); }
    catch { setMessage('Không thể sao chép tự động. Hãy chọn và sao chép nội dung hiển thị.'); }
  };

  async function confirm() {
    if (saving || !portal) return;
    setSaving(true);
    setMessage('');
    try {
      const payload = await api(`/invoices/${invoice.id}/lookup-confirmations`, { method: 'POST', body: {
        provider_id: portal.id, verification_url: url,
        ...Object.fromEntries(editableFields.map(key => [key, selection[key].trim() || null])),
      } });
      const packageText = JSON.stringify(payload);
      setHistory(current => [...current, { provider_id: portal.id, verification_url: url }]);
      setManualPackage(packageText);
      await copy(packageText);
    } catch (error) { setMessage(error.message); }
    finally { setSaving(false); }
  }

  return <details className="lookup invoice-lookup-panel">
    <summary className="btn btn-muted">Tra cứu &amp; xác minh hóa đơn</summary>
    <nav className="lookup-portals" aria-label="Mở nhanh cổng tra cứu">
      {view.portals.map(entry => <a key={entry.id} className="lookup-portal" href={entry.url}
        target="_blank" rel="noopener noreferrer">
        <span className={`lookup-portal-mark lookup-portal-${entry.id}`} aria-hidden="true">
          {portalMarks[entry.id] ?? entry.name}
        </span>
        <span>{entry.name}</span>
      </a>)}
    </nav>
    <label htmlFor="lookup-manual-website">Website tra cứu khác</label>
    <div className="lookup-manual-website">
      <input id="lookup-manual-website" type="url" placeholder="https://…" value={manualWebsite}
        onChange={event => setManualWebsite(event.target.value)} aria-describedby="lookup-manual-hint" />
      {canOpenManual && <a className="btn btn-outline" href={manualUrl} target="_blank"
        rel="noopener noreferrer">Mở URL đã nhập</a>}
    </div>
    <p id="lookup-manual-hint">{manualUrl && !canOpenManual ? 'Nhập URL HTTPS hợp lệ, không chứa thông tin đăng nhập.'
      : 'Kiểm tra tên miền trước khi mở. Hệ thống chỉ mở trang, không gửi dữ liệu hóa đơn.'}</p>
    {view.coverage_incomplete && <p role="status">OCR chưa kiểm tra đầy đủ tài liệu. Vui lòng đối chiếu các trang còn lại.</p>}
    <p>Nền tảng phát hiện: {candidates.provider_name.map(entry => entry.value).join(', ') || 'Chưa xác định'}.</p>
    <label>Nền tảng tra cứu <select value={selection.provider_id} onChange={event => {
      setSelection(current => ({ ...current, provider_id: event.target.value, verification_url: '' }));
      setManualPackage('');
    }}>
      <option value="">Chọn nền tảng</option>
      {view.portals.map(entry => <option key={entry.id} value={entry.id}>{entry.name}</option>)}
    </select></label>
    {urls.length > 0 && <label>Website trên chứng từ <select value={selection.verification_url}
      onChange={event => set('verification_url', event.target.value)}>
      <option value="">Dùng địa chỉ trong danh sách nền tảng</option>
      {urls.map(entry => <option key={entry}>{entry}</option>)}
    </select></label>}
    {candidates.verification_url.length > 0 && <ul>{candidates.verification_url.map(entry => <li key={entry.value}>
      <code>{entry.value}</code> · {sourceLabel[entry.source] ?? 'OCR'}{entry.page ? ` · Trang ${entry.page}` : ''}
      {!entry.open_url && ' · Chưa xác minh để mở tự động'}
    </li>)}</ul>}
    <dl>
      {Object.entries(fields).map(([key, label]) => {
        const editing = editableFields.includes(key);
        const value = editing ? selection[key] : invoice.exact_values?.[key] ?? invoice[key]
          ?? (candidates[key]?.length === 1 ? candidates[key][0].value : null);
        return <React.Fragment key={key}>
          <dt>{label}</dt>
          <dd>{editing ? <input aria-label={label} value={value} onChange={event => set(key, event.target.value)}
            list={`lookup-${key}-choices`} maxLength={80} /> : value ?? 'Chưa có dữ liệu'}
          {editing && <datalist id={`lookup-${key}-choices`}>{candidates[key].map(entry =>
            <option key={entry.value} value={entry.value} label={`${sourceLabel[entry.source] ?? 'OCR'}${entry.page ? ` · Trang ${entry.page}` : ''}`} />)}</datalist>}
          {value && <button type="button" className="btn btn-muted btn-small" onClick={() => copy(String(value))}>Sao chép {label}</button>}</dd>
        </React.Fragment>;
      })}
    </dl>
    <div className="action-buttons">
      {url && <a className="btn btn-primary" href={url} target="_blank" rel="noopener noreferrer">Mở trang tra cứu</a>}
      <button type="button" className="btn btn-outline" disabled={!portal || saving} onClick={confirm}>
        Xác nhận và sao chép cho tiện ích
      </button>
    </div>
    {url && <p>Địa chỉ nút mở: <code>{url}</code></p>}
    {!portal && candidates.verification_url.some(entry => !entry.open_url)
      && <p>Địa chỉ chưa xác minh chỉ được hiển thị dưới dạng văn bản. Hãy kiểm tra với bên phát hành trước khi dùng.</p>}
    {manualPackage && <details><summary>Gói dữ liệu điền biểu mẫu</summary>
      <textarea readOnly aria-label="Gói dữ liệu điền biểu mẫu" value={manualPackage} />
    </details>}
    {history.length > 0 && <details><summary>Lịch sử xác nhận thông tin tra cứu ({history.length})</summary>
      <ul>{history.toReversed().map((entry, index) => <li key={index}>
        {view.portals.find(portal => portal.id === entry.provider_id)?.name} · {entry.verification_url}
        {entry.confirmed_at && ` · ${new Date(entry.confirmed_at).toLocaleString('vi-VN')}`}
      </li>)}</ul>
    </details>}
    {message && <p role="status">{message}</p>}
    <p>Dán gói dữ liệu vào tiện ích trên trang đã mở, hoặc sao chép từng trường. Nhập CAPTCHA và bấm tìm kiếm trên website.</p>
  </details>;
}
