import { randomUUID } from 'node:crypto';
import { isDeepStrictEqual } from 'node:util';

const prefix = '/__hybrid_api';
const invoicePath = '/invoices/901';
const fields = ['items[1].description', 'items[1].unit'];
const itemKeys = ['description', 'unit'];
const suggestion = [
  { field: fields[0], value: { value: 'Bánh ngũ cốc', evidence: 'Bánh ngũ cốc · 2 hộp' } },
  { field: fields[1], value: { value: 'hộp', evidence: '2 hộp' } },
];
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a5AAAAABJRU5ErkJggg==', 'base64');
const scenarios = ['available', 'disabled', 'image_not_approved', 'timeout', 'quota', 'network'];
const sessionHeader = 'x-hybrid-mock-session';
const uuid = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/;

function invoiceFixture(status) {
  const items = [
    { id: 701, line_no: 1, description: 'Bánh ngũ cỏc', unit: null,
      exact_values: { quantity: '2', unit_price: '15000', amount: '30000' } },
    { id: 702, line_no: 2, description: 'Trà túi lọc', unit: 'gói',
      exact_values: { quantity: '1', unit_price: '10000', amount: '10000' } },
  ].map(row => ({ ...row, ...row.exact_values }));
  return {
    id: 901, filename: 'fixture.png', original_filename: 'fixture.png', invoice_number: 'DEMO-901',
    seller_name: 'Cửa hàng mẫu', buyer_name: null, seller_tax_code: null, buyer_tax_code: null,
    invoice_date: '2026-01-01', document_type: 'bill', currency: 'VND', uploaded_by: 501,
    approval_status: 'draft', validation_status: 'needs_review', lookup_status: 'not_applicable',
    history: [], warnings: [], total_amount: '40000', vat_rate: null, vat_amount: null, subtotal: null,
    exact_values: { total_amount: '40000' }, items,
    extraction_state: { status: 'completed', run_id: 801 },
    vision_assistance: {
      version: 1, status, revision: 'a'.repeat(64), extraction_run_id: 801, latest: null,
      targets: fields.map(field => ({ field, item_id: 701, line_no: 1, evidence_state: 'conflict' })),
    },
  };
}

function json(res, status, body) {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' }).end(JSON.stringify(body));
}

async function bytes(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > 8192) throw new Error('Mock request too large');
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

const body = async req => (await bytes(req)).toString();

function editableRows(invoice) {
  return invoice.items.map(row => ({ description: row.description, unit: row.unit, ...row.exact_values }));
}

export function hybridMockApi() {
  const sessions = new Map();
  return async (req, res, pathname) => {
    const path = pathname.slice(prefix.length);
    if (req.headers.authorization) return json(res, 403, { detail: 'Mock accepts no credentials' });
    const explicitId = req.headers[sessionHeader];
    if (explicitId !== undefined && (typeof explicitId !== 'string' || !uuid.test(explicitId))) {
      return json(res, 400, { detail: 'Invalid mock session identifier' });
    }
    if (req.method === 'GET' && path === '/ready') return json(res, 200, { mock: true, sessionProtocol: 2 });
    if (req.method === 'POST' && path === '/scenario') {
      const { scenario } = JSON.parse(await body(req));
      if (!scenarios.includes(scenario)) return json(res, 400, { detail: 'Unknown fixture scenario' });
      const id = explicitId ?? randomUUID();
      const existing = sessions.get(id);
      if (existing) {
        if (existing.scenario !== scenario) return json(res, 409, { detail: 'Mock session scenario mismatch' });
        res.setHeader(sessionHeader, id);
        return json(res, 200, { mock: true });
      }
      const status = ['disabled', 'image_not_approved'].includes(scenario) ? scenario : 'available';
      sessions.set(id, { scenario, invoice: invoiceFixture(status), calls: [] });
      if (sessions.size > 100) sessions.delete(sessions.keys().next().value);
      if (!explicitId) res.setHeader('Set-Cookie', `hybrid_fixture=${id}; Path=${prefix}; HttpOnly; SameSite=Strict`);
      res.setHeader(sessionHeader, id);
      return json(res, 201, { mock: true });
    }
    const id = explicitId ?? (req.headers.cookie || '').match(/(?:^|;\s*)hybrid_fixture=([^;]+)/)?.[1];
    const session = sessions.get(id);
    if (!session) return json(res, 403, { detail: 'No isolated mock session' });
    res.setHeader(sessionHeader, id);
    const { invoice, scenario, calls } = session;
    const view = invoice.vision_assistance;
    if (req.method === 'GET') {
      if (path === '/ledger') return json(res, 200, calls);
      if (path === '/fixture.png') return res.writeHead(200, { 'Content-Type': 'image/png' }).end(png);
      if (path === invoicePath) return json(res, 200, invoice);
      if (path === '/invoices') return json(res, 200, [invoice]);
      if (path === invoicePath + '/file') return res.writeHead(200, { 'Content-Type': 'image/png' }).end(png);
      if (['/finance/categories', ...['corrections', 'lookups', 'category/history'].map(s => invoicePath + '/' + s)].includes(path)) return json(res, 200, []);
      if (path === invoicePath + '/category') return json(res, 200, { category: '', version: 0 });
      if (path === invoicePath + '/verification-report') return json(res, 200, {});
      if (path === '/approval-sla/summary') return json(res, 200, { invoices: {} });
    }
    if (req.method === 'POST' && path === '/invoices/upload') {
      // Accept only the generated, one-pixel upload specimen.
      const upload = await bytes(req);
      const separator = Buffer.from('\r\n\r\n');
      const boundary = /boundary=([\w-]+)$/.exec(req.headers['content-type'] || '')?.[1];
      const end = Buffer.from(`\r\n--${boundary}--\r\n`);
      const start = upload.indexOf(separator);
      if (!boundary || start < 0 || !upload.subarray(0, start).includes('filename="fixture.png"')
          || !upload.subarray(-end.length).equals(end)
          || !upload.subarray(start + separator.length, -end.length).equals(png)) {
        return json(res, 422, { detail: 'Use the synthetic fixture image only' });
      }
      calls.push({ kind: 'upload' });
      return json(res, 201, invoice);
    }
    if (req.method === 'POST' && path === invoicePath + '/vision-proposals') {
      const input = JSON.parse(await body(req));
      calls.push({ kind: 'proposal', input });
      if (!view || view.status !== 'available' || !isDeepStrictEqual(input, {
        extraction_run_id: view.extraction_run_id, revision: view.revision, fields,
      })) return json(res, 409, { detail: 'vision_revision_changed' });
      if (scenario === 'network') {
        // Acknowledge the socket so Chromium cannot replay the POST. The
        // fixture discards this reply and rejects fetch for the application.
        res.setHeader('X-Hybrid-Mock-Network-Error', '1');
        return res.writeHead(204).end();
      }
      if (scenario === 'timeout' || scenario === 'quota') {
        return json(res, 200, { status: 'failed', reason: scenario === 'quota' ? 'rate_limit' : 'timeout' });
      }
      view.latest = { status: 'completed', version: 1, extraction_run_id: view.extraction_run_id,
        revision: view.revision, request_key: 'b'.repeat(64), fields, proposal: { cells: suggestion } };
      return json(res, 200, view.latest);
    }
    if (req.method === 'POST' && path === '/invalidate') {
      const { change } = JSON.parse(await body(req));
      if (!view || !['run', 'row', 'locked'].includes(change)) return json(res, 400, {});
      view.revision = 'c'.repeat(64);
      if (change === 'run') view.extraction_run_id = ++invoice.extraction_state.run_id;
      if (change === 'row') invoice.items.shift();
      if (change === 'locked') invoice.approval_status = 'approved';
      if (change !== 'run') delete invoice.vision_assistance;
      return json(res, 200, { changed: true });
    }
    if (req.method === 'PUT' && path === invoicePath) {
      const input = JSON.parse(await body(req));
      calls.push({ kind: 'save', input });
      const proof = input.vision_selection;
      if (!view?.latest || invoice.approval_status !== 'draft' || proof?.revision !== view.revision
          || proof.request_key !== view.latest.request_key) return json(res, 409, { detail: 'vision_revision_changed' });
      const expected = editableRows(invoice);
      for (const field of proof.fields || []) {
        const index = fields.indexOf(field);
        if (index < 0) return json(res, 409, { detail: 'Invalid mock cell' });
        expected[0][itemKeys[index]] = suggestion[index].value.value;
      }
      if (!proof.fields?.length || Object.keys(input).length !== 2 || !isDeepStrictEqual(input.items, expected)) {
        return json(res, 422, { detail: 'Only the selected mock cells may change' });
      }
      invoice.items[0] = { ...invoice.items[0], ...expected[0] };
      delete invoice.vision_assistance;
      return json(res, 200, invoice);
    }
    calls.push({ kind: 'blocked', method: req.method, path });
    return json(res, 403, { detail: 'Mock route blocked' });
  };
}
