// Exact decimal literals travel as strings; no binary arithmetic or OCR score.
export function reviewDecimal(value) {
  if (value == null || String(value).trim() === '') return null;
  const text=String(value).trim();
  if (!/^[+-]?\d+(?:\.\d*)?$/.test(text)) throw new Error('Giá trị số chưa hợp lệ; dữ liệu chưa được lưu.');
  return text;
}
export function reviewMoney(value) {
  const literal=reviewDecimal(value);
  if (literal==null) return '—';
  const [whole,fraction='']=literal.split('.');
  const decimals=fraction.replace(/0+$/,'');
  return `${whole.replace(/\B(?=(\d{3})+(?!\d))/g,'.')}${decimals?','+decimals:''} đ`;
}
export function reviewFieldState(data,key,value,originalValue) {
  if (String(value??'')!==String(originalValue??'')) return {state:'unsaved',label:'Chưa lưu'};
  if (key.startsWith('items[') && String(value??'').trim()==='') return {state:'insufficient_evidence',label:'Chưa có dữ liệu'};
  if (data.extraction_review?.edited_fields?.some(field=>field===key || key.startsWith(field+'.'))) return {state:'corrected',label:'Đã chỉnh sửa'};
  const observation=data.ocr?.field_observations?.[key]?.state;
  const states={extracted:'Đã trích xuất',needs_review:'Cần kiểm tra',uncertain:'Cần kiểm tra',
    unreadable:'Không đọc được',absent:'Không xuất hiện',not_present:'Không xuất hiện',
    not_applicable:'Không áp dụng',not_observed:'Chưa đủ bằng chứng',insufficient_evidence:'Chưa đủ bằng chứng'};
  const state=observation || (value!=null && String(value).trim()!==''?'extracted':'insufficient_evidence');
  return {state,label:states[state] || 'Cần kiểm tra'};
}
