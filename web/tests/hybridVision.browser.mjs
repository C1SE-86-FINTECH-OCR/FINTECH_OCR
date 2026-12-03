// Run explicitly. Reuse an installed Playwright module and browser.
import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { pathToFileURL } from 'node:url';

const driver = process.env.PLAYWRIGHT_CORE_MODULE;
assert.ok(driver, 'Set PLAYWRIGHT_CORE_MODULE to the existing playwright-core/index.mjs');
const { chromium } = await import(pathToFileURL(driver));
const mockPort = Number(process.env.HYBRID_VISION_MOCK_PORT ?? 5173);
assert.ok(Number.isInteger(mockPort) && mockPort > 0 && mockPort <= 65535, 'Invalid local mock port');
const origin = `http://127.0.0.1:${mockPort}`;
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


const kinds = async ledger => (await ledger()).map(call => call.kind);
const region = page => page.getByRole('list', { name: 'Danh sách tệp đang tải và đã xử lý' });

async function upload(page) {
  await page.getByRole('link', { name: 'Upload mẫu' }).click();
  const png = await page.evaluate(async prefix => Array.from(new Uint8Array(await (await fetch(prefix + '/fixture.png')).arrayBuffer())), api);
  const input = page.locator('input[type="file"][aria-label="Chọn hóa đơn"]');
  assert.equal(await input.count(), 1);
  await input.setInputFiles({ name: 'fixture.png', mimeType: 'image/png', buffer: Buffer.from(png) });
  assert.equal(await page.getByRole('checkbox', { name: /Tôi có quyền chia sẻ/ }).count(), 0);
  await page.getByRole('button', { name: 'Tải hóa đơn lên', exact: true }).click();
}

try {
  for (const width of [1440, 390]) {
    await scenario('available', width, async (page, ledger, mockGet) => {
      assert.deepEqual(await kinds(ledger), []);
      await upload(page);
      await region(page).getByText('Đang xử lý AI', { exact: true }).waitFor();
      await region(page).getByText('Gemini đã hoàn tất đối chiếu hóa đơn.', { exact: true }).waitFor();
      await region(page).getByRole('button', { name: 'Xem chi tiết' }).click();
      const review = page.getByRole('heading', { name: 'Kiểm tra dữ liệu và đề xuất' });
      await review.waitFor();
      assert.deepEqual(await kinds(ledger), ['upload', 'automatic_vision']);
      assert.equal(await page.getByRole('button', { name: /Yêu cầu Gemini/ }).count(), 0);
      const original = await (await mockGet('/invoices/901')).json();
      const addRow = page.getByRole('button', { name: 'Dùng dòng đề xuất' });
      await addRow.click();
      assert.deepEqual(await kinds(ledger), ['upload', 'automatic_vision']);
      await page.getByRole('button', { name: 'Hủy thay đổi chưa lưu' }).click();
      await addRow.click();
      const [saved] = await Promise.all([
        page.waitForResponse(reply => reply.url() === origin + api + '/invoices/901' && reply.request().method() === 'PUT'),
        page.getByRole('button', { name: 'Lưu thay đổi và kiểm tra lại' }).click(),
      ]);
      assert.equal(saved.status(), 200, saved.ok() ? undefined : await saved.text());
      const updated = await (await mockGet('/invoices/901')).json();
      assert.deepEqual(updated.items.slice(0, 2), original.items);
      assert.equal(updated.total_amount, original.total_amount);
      assert.equal(updated.items[2].description, 'Sữa tươi');
      await page.reload();
      assert.deepEqual(await kinds(ledger), ['upload', 'automatic_vision', 'save']);
    });
  }
  for (const [name, consent, reason, message] of [
    ['timeout', true, 'timeout', 'AI không khả dụng'],
    ['quota', true, 'rate_limit', 'Gemini đang đạt giới hạn lượt xử lý. Vui lòng kiểm tra kết quả OCR.'],
    ['network', true, 'provider_error', 'Google Gemini tạm thời không phản hồi. OCR đã hoàn tất, vui lòng kiểm tra dữ liệu.'],
    ['review_missing', false, 'system_sharing_disabled', 'Chưa bật chính sách chia sẻ cấp hệ thống. Chỉ xử lý bằng OCR cục bộ.'],
  ]) {
    await scenario(name, 390, async (page, ledger, mockGet) => {
      await upload(page);
      await region(page).getByRole('button', { name: 'Xem chi tiết' }).waitFor();
      const invoice = await (await mockGet('/invoices/901')).json();
      assert.equal(invoice.items.length, 2);
      assert.equal(invoice.upload_vision.reason, reason);
      assert.deepEqual(await kinds(ledger), consent ? ['upload', 'automatic_vision'] : ['upload']);
      assert.equal(await region(page).getByText(message, { exact: true }).count(), 1);
      await region(page).getByRole('button', { name: 'Xem chi tiết' }).click();
      const retry = page.getByRole('button', { name: 'Thử lại AI', exact: true });
      if (!['network', 'timeout'].includes(name)) {
        await page.getByRole('heading', { name: 'Chi tiết hóa đơn' }).waitFor();
        assert.equal(await retry.count(), 0);
        return;
      }
      await retry.waitFor();
      assert.equal(await page.getByRole('checkbox', { name: /Tôi có quyền chia sẻ toàn bộ ảnh gốc/ }).count(), 0);
      await retry.evaluate(button => { button.click(); button.click(); });
      await page.getByText('Đang thử lại AI…', { exact: true }).waitFor();
      if (name === 'network') {
        await page.getByRole('button', { name: 'Dùng dòng đề xuất' }).waitFor();
        assert.equal(await retry.count(), 0);
      } else {
        await page.getByText('Gemini phản hồi quá thời gian chờ.', { exact: true }).waitFor();
        assert.ok(await retry.isEnabled());
      }
      assert.deepEqual(await kinds(ledger), ['upload', 'automatic_vision', 'proposal']);
      assert.equal((await (await mockGet('/invoices/901')).json()).items.length, 2);
    });
  }
  await scenario('review_missing', 390, async (page, ledger, mockGet) => {
    const cancel = page.getByRole('button', { name: 'Hủy hóa đơn', exact: true });
    page.once('dialog', dialog => dialog.dismiss());
    await cancel.click();
    assert.deepEqual(await kinds(ledger), []);
    page.once('dialog', dialog => dialog.accept());
    await cancel.click();
    await page.getByRole('heading', { name: 'Danh sách hóa đơn mẫu' }).waitFor();
    assert.deepEqual(await kinds(ledger), ['delete']);
    assert.equal((await mockGet('/invoices/901')).status(), 404);
  });
} finally {
  await browser.close();
}
