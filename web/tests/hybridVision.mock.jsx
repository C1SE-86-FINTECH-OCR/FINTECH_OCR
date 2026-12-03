import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Link, MemoryRouter, Route, Routes } from 'react-router-dom';
import '../src/styles.css';
import '../src/mobile.css';

const fixtureUrl = '/tests/hybridVision.mock.html';
const prefix = '/__hybrid_api';
const scenarios = {
  available: 'Có thể yêu cầu', review_missing: 'Kiểm tra toàn ảnh · OCR thiếu dòng', attestation: 'Xác nhận quyền chia sẻ', disabled: 'Tính năng tắt', image_not_approved: 'Ảnh chưa được phê duyệt',
  quota: 'Hết quota', timeout: 'Timeout', network: 'Lỗi kết nối',
};
const scenario = new URLSearchParams(location.search).get('scenario') || 'available';
const user = { id: 501, role: 'employee', full_name: 'Nhân viên mẫu' };
const root = createRoot(document.getElementById('root'));

async function control(path, input) {
  const response = await fetch(prefix + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(input),
  });
  if (!response.ok || response.headers.get('X-Hybrid-Mock') !== '1') throw new Error('Mock không khả dụng.');
}

async function start() {
  // Refuse an existing application session before importing the real API client.
  if (localStorage.getItem('fintech_token')) throw new Error('Hãy mở bản kiểm thử trong cửa sổ riêng tư mới.');
  const marker = await fetch(prefix + '/ready', { cache: 'no-store' });
  if (!marker.ok || marker.headers.get('X-Hybrid-Mock') !== '1') throw new Error('Cần khởi động Vite bằng cấu hình mock.');
  await control('/scenario', { scenario });
  if (scenario === 'network') {
    const originalFetch = window.fetch.bind(window);
    const proposalUrl = new URL(prefix + '/invoices/901/vision-proposals', location.origin).href;
    window.fetch = async (input, options) => {
      const response = await originalFetch(input, options);
      if (options?.method === 'POST' && new URL(String(input), location.origin).href === proposalUrl
          && response.headers.get('X-Hybrid-Mock') === '1'
          && response.headers.get('X-Hybrid-Mock-Network-Error') === '1') {
        throw new TypeError('Simulated lost mock response');
      }
      return response;
    };
  }
  const [{ api, ROOT }, { default: InvoiceDetailPage }, { default: UploadPage }] = await Promise.all([
    import('../src/api.js'), import('../src/InvoiceDetailPage.jsx'), import('../src/UploadPage.jsx'),
  ]);
  if (ROOT !== prefix) throw new Error('API root ngoài phạm vi mock.');

  function Detail() {
    const [state, setState] = useState({ busy: true });
    const sequence = useRef(0);
    const reload = useCallback(async () => {
      const request = ++sequence.current;
      setState(current => ({ ...current, busy: true }));
      try {
        const data = await api('/invoices/901');
        if (request === sequence.current) setState({ data, busy: false });
      } catch (error) {
        if (request === sequence.current) setState({ error: error.message, busy: false });
      }
    }, []);
    useEffect(() => { void reload(); return () => { sequence.current++; }; }, [reload]);
    const [controlError, setControlError] = useState('');

    async function invalidate(change) {
      try {
        await control('/invalidate', { change });
        await reload();
      } catch (error) {
        setControlError(error.message);
      }
    }
    return <>
      {scenario === 'available' && <div className="action-buttons" aria-label="Mô phỏng thay đổi dữ liệu">
        <button className="btn btn-outline" onClick={() => invalidate('run')}>Đổi lần trích xuất</button>
        <button className="btn btn-outline" onClick={() => invalidate('row')}>Xóa dòng nguồn</button>
        <button className="btn btn-outline" onClick={() => invalidate('locked')}>Khóa hóa đơn mẫu</button>
      </div>}
      {controlError && <p role="alert">{controlError}</p>}
      <InvoiceDetailPage user={user} id="901" reload={reload} {...state} />
    </>;
  }

  root.render(<MemoryRouter initialEntries={['/invoices/901']}>
    <main style={{ maxWidth: 1440, margin: '0 auto', padding: 12 }}>
      <p><strong>Môi trường mock · Hóa đơn tổng hợp DEMO-901</strong></p>
      <label>Kịch bản <select value={scenario} onChange={event => location.assign(fixtureUrl + '?scenario=' + event.target.value)}>
        {Object.entries(scenarios).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></label>
      <nav className="action-buttons" aria-label="Điều hướng bản kiểm thử">
        <Link to="/invoices/901">Chi tiết mẫu</Link>
        <Link to="/upload">Upload mẫu</Link>
        <a href={prefix + '/ledger'} target="_blank" rel="noreferrer">Nhật ký API mock</a>
        <a href={prefix + '/fixture.png'} download="fixture.png">Tải ảnh tổng hợp</a>
      </nav>
      <Routes>
        <Route path="/invoices/901" element={<Detail />} />
        <Route path="/invoices" element={<h2>Danh sách hóa đơn mẫu</h2>} />
        <Route path="/upload" element={<UploadPage />} />
      </Routes>
    </main>
  </MemoryRouter>);
}

start().catch(error => root.render(<p role="alert">{error.message}</p>));
