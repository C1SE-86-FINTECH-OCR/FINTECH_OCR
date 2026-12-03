import { adapters, fillPortal } from './adapters.js';

const status = document.querySelector('#status');
const input = document.querySelector('#payload');
const button = document.querySelector('#fill');
button.addEventListener('click', async () => {
  button.disabled = true;
  try {
    if (input.value.length > 4096) throw new Error();
    const data = JSON.parse(input.value);
    const adapter = Object.hasOwn(adapters, data.provider) ? adapters[data.provider] : null;
    if (data.version !== 1 || !adapter || !data.fields || typeof data.fields !== 'object') {
      status.textContent = 'Nền tảng này chưa có adapter. Hãy sao chép từng trường.';
      return;
    }
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!tab?.url || !tab.id || new URL(tab.url).origin !== new URL(adapter.url).origin) {
      status.textContent = 'Hãy mở đúng website của nền tảng đã xác nhận.';
      return;
    }
    const values = Object.fromEntries(Object.keys(adapter.fields).map(key => [key, data.fields[key]]));
    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId: tab.id }, func: fillPortal, args: [adapter.url, data.url, adapter.fields, values],
    });
    status.textContent = result?.mismatch ? 'Đường dẫn đã thay đổi. Hãy kiểm tra website và điền thủ công.'
      : result?.filled ? `Đã điền ${result.filled} trường. Hãy kiểm tra và tự tìm kiếm.`
        : 'Không thấy trường phù hợp. Hãy chọn đúng biểu mẫu hoặc sao chép thủ công.';
    if (result?.filled) input.value = '';
  } catch {
    status.textContent = 'Gói dữ liệu không hợp lệ hoặc không thể điền trên tab này.';
  } finally {
    button.disabled = false;
  }
});
