// Run explicitly. Reuse an installed Playwright module and browser.
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { pathToFileURL } from 'node:url';

const driver = process.env.PLAYWRIGHT_CORE_MODULE;
assert.ok(driver, 'Set PLAYWRIGHT_CORE_MODULE to the existing playwright-core/index.mjs');
const { chromium } = await import(pathToFileURL(driver));
const origin = 'http://127.0.0.1:5173';
const fixture = '/tests/hybridVision.mock.html';
const api = '/__hybrid_api';
const sessionHeader = 'x-hybrid-mock-session';
const executablePath = process.env.PLAYWRIGHT_BROWSER_EXECUTABLE;
const browser = await chromium.launch(executablePath ? { headless: true, executablePath } : { headless: true });

async function scenario(name, width, check) {
  const sessionId = randomUUID();
  const sessionHeaders = { [sessionHeader]: sessionId };
  const context = await browser.newContext({ viewport: { width, height: 850 }, serviceWorkers: 'block',
    isMobile: width < 500, hasTouch: width < 500 });
  const blocked = [];
  const errors = [];
  let verified = false;
  await context.route('**/*', async route => {
    const request = route.request();
    const { origin: target, pathname } = new URL(request.url());
    if (target === origin && pathname === fixture && request.method() === 'GET') {
      const response = await route.fetch({ maxRedirects: 0 });
      if (response.headers()['x-hybrid-mock'] === '1' && response.status() === 200) {
        verified = true;
        return route.fulfill({ response });
      }
      await route.abort();
      throw new Error('Vite fixture did not identify itself as the hybrid mock server');
    }
    if (verified && target === origin && pathname.startsWith(api + '/')) {
      // Use a one-shot HTTP transport. Even a stale mock dropping the socket
      // cannot cause Chromium to replay a proposal forwarded by this route.
      try {
        const response = await route.fetch({
          headers: { ...request.headers(), ...sessionHeaders }, maxRetries: 0, maxRedirects: 0,
        });
        return route.fulfill({ response });
      } catch {
        return route.abort('failed');
      }
    }
    if (verified && target === origin && request.method() === 'GET'
        && /^(?:\/src\/|\/node_modules\/|\/@(?:vite|id)\/|\/@react-refresh$|\/tests\/hybridVision\.mock\.jsx$)/.test(pathname)) {
      return route.continue();
    }
    blocked.push({ origin: target, path: pathname });
    return route.abort();
  });
  const page = await context.newPage();
  const saveStatuses = [];
  let proposalRequests = 0;
  page.on('request', request => {
    if (request.url() === origin + api + '/invoices/901/vision-proposals' && request.method() === 'POST') {
      proposalRequests++;
    }
  });
  page.on('pageerror', error => errors.push(error.message));
  page.on('response', response => {
    if (response.url() === origin + api + '/invoices/901' && response.request().method() === 'PUT') {
      saveStatuses.push(response.status());
    }
  });
  const mockGet = async path => {
    const response = await page.request.get(origin + api + path, { headers: sessionHeaders, maxRedirects: 0 });
    assert.equal(response.headers()['x-hybrid-mock'], '1');
    if (path !== '/ready') assert.equal(response.headers()[sessionHeader], sessionId);
    return response;
  };
  const ledger = async () => {
    const response = await mockGet('/ledger');
    assert.equal(response.status(), 200);
    return response.json();
  };
  try {
    // Check the server version before bootstrapping a scenario.
    const ready = await mockGet('/ready');
    assert.equal(ready.status(), 200);
    assert.equal((await ready.json()).sessionProtocol, 2, 'Restart Vite with the updated Hybrid OCR mock config');
    await page.goto(origin + fixture + '?scenario=' + name);
    await page.getByRole('heading', { name: 'Chi tiết hóa đơn' }).waitFor();
    await page.getByRole('heading', { name: 'Hỗ trợ đọc lại bằng AI' }).waitFor();
    // These GET probes target only the verified local mock host.
    const denied = await page.request.get(origin + '/api/v1/invoices/901');
    assert.equal(denied.headers()['x-hybrid-mock'], '1');
    assert.equal(denied.status(), 403);
    await check(page, ledger, mockGet);
    assert.deepEqual(errors, []);
    assert.deepEqual(blocked.filter(entry => entry.origin !== 'https://fonts.googleapis.com'), []);
    const calls = await ledger();
    assert.ok(!calls.some(call => call.kind === 'blocked'));
    assert.equal(proposalRequests, calls.filter(call => call.kind === 'proposal').length,
      'Browser proposal requests must match mock server receipts');
    console.log(`PASS ${name} @ ${width}px`);
  } catch (error) {
    const dom = await page.evaluate(() => {
      const bar = document.querySelector('.invoice-save-bar');
      return {
        saveBar: bar ? (bar.classList.contains('is-clean') ? 'clean' : 'active') : 'absent',
        saveDisabled: bar?.querySelector('.btn-primary')?.disabled ?? null,
        dirty: Boolean(bar?.querySelector('.is-dirty')),
        toastPresent: Boolean(document.querySelector('.toast[role="alert"]')),
      };
    }).catch(() => null);
    const mockActions = await ledger().then(calls => calls.map(call => call.kind)).catch(() => null);
    console.error(JSON.stringify({ scenario: name, sessionId, width, dom, saveStatuses, proposalRequests, mockActions }));
    throw error;
  } finally {
    await context.close();
  }
}

const requestButton = page => page.getByRole('button', { name: 'Yêu cầu Gemini đọc lại' });
const saveButton = page => page.getByRole('button', { name: 'Lưu thay đổi và kiểm tra lại' });
const useButtons = page => page.getByRole('button', { name: 'Dùng đề xuất', exact: true });
const proposalCard = (page, fieldLabel) => page.getByRole('article').filter({
  has: page.getByRole('heading', { name: `Dòng 1 · ${fieldLabel}`, exact: true }),
});
const useProposal = (page, fieldLabel) => useButtons(proposalCard(page, fieldLabel));
const nameInput = page => page.getByRole('textbox', { name: 'Dòng hàng 1 tên', exact: true });
const unitInput = page => page.getByRole('textbox', { name: 'Dòng hàng 1 đơn vị', exact: true });
const kinds = async ledger => (await ledger()).map(call => call.kind);

try {
  for (const width of [1440, 390]) {
    await scenario('available', width, async (page, ledger, mockGet) => {
      assert.deepEqual(await kinds(ledger), []);
      await page.reload();
      await requestButton(page).waitFor();
      assert.deepEqual(await kinds(ledger), []);
      await page.getByRole('link', { name: 'Upload mẫu' }).click();
      const png = await page.evaluate(async prefix => Array.from(new Uint8Array(await (await fetch(prefix + '/fixture.png')).arrayBuffer())), api);
      const uploadInput = page.locator('input[type="file"][aria-label="Chọn hóa đơn"]');
      await uploadInput.waitFor({ state: 'attached' });
      assert.equal(await uploadInput.count(), 1, 'Expected exactly one invoice upload input');
      await uploadInput.setInputFiles({ name: 'fixture.png', mimeType: 'image/png', buffer: Buffer.from(png) });
      await page.getByRole('button', { name: 'Tải hóa đơn lên', exact: true }).click();
      await page.getByRole('list', { name: 'Danh sách tệp đang tải và đã xử lý' })
        .getByRole('button', { name: 'Xem chi tiết', exact: true }).waitFor();
      assert.deepEqual(await kinds(ledger), ['upload']);
      await page.getByRole('link', { name: 'Chi tiết mẫu' }).click();
      await requestButton(page).waitFor();
      assert.deepEqual(await kinds(ledger), ['upload']);
      const [proposalResponse] = await Promise.all([
        page.waitForResponse(response => response.url() === origin + api + '/invoices/901/vision-proposals'
          && response.request().method() === 'POST'),
        requestButton(page).click(),
      ]);
      assert.equal(proposalResponse.status(), 200);
      assert.equal((await proposalResponse.json()).status, 'completed');
      const descriptionCard = proposalCard(page, 'Tên hàng');
      const unitCard = proposalCard(page, 'Đơn vị tính');
      await descriptionCard.getByText('Bánh ngũ cốc', { exact: true }).waitFor();
      await unitCard.getByText('hộp', { exact: true }).waitFor();
      assert.match(await descriptionCard.locator('p').filter({ hasText: 'Bằng chứng Gemini đọc được' }).innerText(),
        /Bánh ngũ cốc · 2 hộp$/);
      assert.match(await unitCard.locator('p').filter({ hasText: 'Bằng chứng Gemini đọc được' }).innerText(),
        /2 hộp$/);
      assert.deepEqual(await kinds(ledger), ['upload', 'proposal']);
      assert.deepEqual((await ledger())[1].input.fields, ['items[1].description', 'items[1].unit']);
      assert.equal(await nameInput(page).inputValue(), 'Bánh ngũ cỏc');
      assert.equal(await unitInput(page).inputValue(), '');
      await useProposal(page, 'Tên hàng').click();
      assert.equal(await nameInput(page).inputValue(), 'Bánh ngũ cốc');
      assert.equal(await unitInput(page).inputValue(), '');
      assert.deepEqual(await kinds(ledger), ['upload', 'proposal']);
      await page.getByRole('button', { name: 'Hủy thay đổi chưa lưu' }).click();
      assert.equal(await nameInput(page).inputValue(), 'Bánh ngũ cỏc');
      assert.deepEqual(await kinds(ledger), ['upload', 'proposal']);
      await useProposal(page, 'Đơn vị tính').click();
      assert.equal(await unitInput(page).inputValue(), 'hộp');
      await page.locator('.invoice-save-bar')
        .getByText('Có thay đổi chưa lưu', { exact: true }).waitFor();
      assert.deepEqual(await kinds(ledger), ['upload', 'proposal']);
      const invoiceUrl = origin + api + '/invoices/901';
      const beforeResponse = await mockGet('/invoices/901');
      assert.equal(beforeResponse.status(), 200);
      const beforeSave = await beforeResponse.json();
      assert.equal(beforeSave.items[0].unit, null);
      const [saveResponse] = await Promise.all([
        page.waitForResponse(response => response.url() === invoiceUrl && response.request().method() === 'PUT'),
        saveButton(page).click(),
      ]);
      assert.equal(saveResponse.status(), 200, 'Mock invoice PUT must succeed');
      const savedInvoice = await saveResponse.json();
      assert.deepEqual(await kinds(ledger), ['upload', 'proposal', 'save']);
      const saved = (await ledger())[2].input;
      assert.deepEqual(saved.vision_selection.fields, ['items[1].unit']);
      assert.deepEqual(saved.items, [
        { description: 'Bánh ngũ cỏc', unit: 'hộp', quantity: '2', unit_price: '15000', amount: '30000' },
        { description: 'Trà túi lọc', unit: 'gói', quantity: '1', unit_price: '10000', amount: '10000' },
      ]);
      const expectedItems = [{ ...beforeSave.items[0], unit: 'hộp' }, ...beforeSave.items.slice(1)];
      assert.deepEqual(savedInvoice.items, expectedItems);
      const persistedResponse = await mockGet('/invoices/901');
      assert.equal(persistedResponse.status(), 200);
      const persisted = await persistedResponse.json();
      assert.deepEqual(persisted.items, expectedItems);
      for (const invoice of [savedInvoice, persisted]) {
        for (const field of ['subtotal', 'vat_rate', 'vat_amount', 'total_amount', 'currency', 'exact_values']) {
          assert.deepEqual(invoice[field], beforeSave[field], `Save changed ${field}`);
        }
      }
      await page.locator('.invoice-save-bar.is-clean').getByText('Không có thay đổi chưa lưu', { exact: true }).waitFor();
      assert.equal(await unitInput(page).inputValue(), 'hộp');
      assert.equal(await nameInput(page).inputValue(), 'Bánh ngũ cỏc');
      assert.equal(await page.getByRole('button', { name: 'Hủy thay đổi chưa lưu' }).count(), 0);
      assert.deepEqual(await kinds(ledger), ['upload', 'proposal', 'save']);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2), true);
    });
  }

  for (const label of ['Đổi lần trích xuất', 'Xóa dòng nguồn', 'Khóa hóa đơn mẫu']) {
    await scenario('available', 1440, async (page, ledger) => {
      await requestButton(page).click();
      await useProposal(page, 'Tên hàng').click();
      await page.getByRole('button', { name: label }).click();
      await page.getByText('Không thể lưu đề xuất này.', { exact: false }).waitFor();
      assert.equal(await useButtons(page).count(), 0);
      assert.equal(await saveButton(page).isDisabled(), true);
      assert.deepEqual(await kinds(ledger), ['proposal']);
    });
  }

  for (const [name, message] of Object.entries({
    disabled: 'Tính năng đọc lại bằng AI hiện chưa khả dụng.',
    image_not_approved: 'Yêu cầu bị từ chối. Kiểm tra quyền truy cập và phê duyệt gửi ảnh.',
    timeout: 'Gemini phản hồi quá thời gian chờ.',
    quota: 'Đã đến giới hạn lượt đọc AI. Vui lòng thử lại sau.',
    network: 'Không kết nối được dịch vụ đọc lại. Hãy kiểm tra kết nối và tải lại kết quả.',
  })) {
    await scenario(name, 390, async (page, ledger) => {
      assert.deepEqual(await kinds(ledger), []);
      if (name === 'disabled' || name === 'image_not_approved') assert.equal(await requestButton(page).count(), 0);
      else if (name === 'network') {
        const [response] = await Promise.all([
          page.waitForResponse(reply => reply.url() === origin + api + '/invoices/901/vision-proposals'
            && reply.request().method() === 'POST'),
          requestButton(page).click(),
        ]);
        assert.equal(response.status(), 204);
        assert.equal(response.headers()['x-hybrid-mock-network-error'], '1');
      } else await requestButton(page).click();
      await page.getByText(message, { exact: true }).waitFor();
      const expected = name === 'disabled' || name === 'image_not_approved' ? [] : ['proposal'];
      assert.deepEqual(await kinds(ledger), expected);
      assert.equal(await useButtons(page).count(), 0);
    });
  }
} finally {
  await browser.close();
}
