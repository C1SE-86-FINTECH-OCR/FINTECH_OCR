import test from 'node:test';
import assert from 'node:assert/strict';
import {reviewDecimal,reviewMoney,reviewFieldState} from '../src/invoiceReview.js';

test('Added rows do not mark blank cells as corrected', () => {
  const data = { extraction_review: { edited_fields: ['items[1]'] } };
  assert.equal(reviewFieldState(data, 'items[1].unit', '', null).label, 'Chưa có dữ liệu');
  assert.equal(reviewFieldState(data, 'items[1].amount', '0', '0').label, 'Đã chỉnh sửa');
});

test('Review preserves exact money, zero and null without floating point conversion',()=>{
 assert.equal(reviewDecimal('90071992547409.91'),'90071992547409.91');
 assert.equal(reviewMoney('20000000.01'),'20.000.000,01 đ');
 assert.equal(reviewDecimal('0'),'0');assert.equal(reviewDecimal(''),null);
 assert.throws(()=>reviewDecimal('not-a-number'));
});
test('Review field states do not call absent fields errors or invent confidence',()=>{
 const data={ocr:{field_observations:{buyer_tax_code:{state:'not_present'},seller_tax_code:{state:'unreadable'}}},
   extraction_review:{edited_fields:['seller_name']}};
 assert.equal(reviewFieldState(data,'buyer_tax_code','','').label,'Không xuất hiện');
 assert.equal(reviewFieldState(data,'seller_tax_code','','').label,'Không đọc được');
 assert.equal(reviewFieldState(data,'seller_name','Reviewed','Reviewed').label,'Đã chỉnh sửa');
 assert.equal(reviewFieldState(data,'seller_name','Unsaved','Reviewed').label,'Chưa lưu');
 assert.equal(reviewFieldState(data,'vat_amount','','').label,'Chưa đủ bằng chứng');
});
