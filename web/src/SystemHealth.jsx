import React,{useEffect,useState,useRef} from 'react';
import {Activity,RefreshCw,ChevronDown,Server,Database,ScanText,Sparkles,Landmark,Smartphone} from 'lucide-react';
import {api} from './api';
const names={backend:'Backend',database:'PostgreSQL',ocr:'OCR',gemini:'Gemini AI',tax:'VietQR/Casso',mobile:'Mobile Gateway/ngrok'};
const icons={backend:Server,database:Database,ocr:ScanText,gemini:Sparkles,tax:Landmark,mobile:Smartphone};
const groups=[['healthy','Hoạt động'],['limited','Hạn chế'],['error','Lỗi'],['unknown','Chưa xác định']];
const labels={healthy:'Hoạt động bình thường',limited:'Hoạt động hạn chế',error:'Có dịch vụ gặp lỗi',unknown:'Chưa xác định đầy đủ'};
const notes={recent_operation_succeeded:'Lần xử lý gần nhất thành công',recent_operation_failed:'Lần xử lý gần nhất gặp lỗi',no_recent_observation:'Chưa có lần xử lý được ghi nhận',observation_expired:'Dữ liệu trạng thái đã cũ',local_probe_succeeded:'Kiểm tra cục bộ thành công',local_probe_failed:'Kiểm tra cục bộ thất bại',slow_response:'Phản hồi chậm',not_confirmed:'Chưa xác nhận kết nối',local_gateway_ready_internet_unverified:'Gateway cục bộ sẵn sàng; chưa xác nhận Internet',probe_timeout:'Hết thời gian kiểm tra',probe_failed:'Không kiểm tra được',request_served:'Máy chủ đang trả lời',partial_provider_observation:'Chưa xác nhận đủ cả VietQR và Casso'};
export default function SystemHealth(){
 const [data,setData]=useState(null),[busy,setBusy]=useState(false),[open,setOpen]=useState(false),[failed,setFailed]=useState(false);
 const [selected,setSelected]=useState(null);
 const active=useRef(false),mounted=useRef(false),lastRequest=useRef(0);
 async function refresh(){
  if(active.current||document.hidden||Date.now()-lastRequest.current<5000)return;
  lastRequest.current=Date.now();
  active.current=true;setBusy(true);
  const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),5000);
  try{const result=await api('/system/health',{signal:controller.signal});if(mounted.current){setData(result);setFailed(false)}}
  catch{if(mounted.current)setFailed(true)}
  finally{clearTimeout(timeout);active.current=false;if(mounted.current)setBusy(false)}
 }
 useEffect(()=>{mounted.current=true;refresh();const timer=setInterval(refresh,60000);const visible=()=>{if(!document.hidden)refresh()};document.addEventListener('visibilitychange',visible);return()=>{mounted.current=false;clearInterval(timer);document.removeEventListener('visibilitychange',visible)}},[]);
 const state=failed?'error':data?.state||'unknown',services=data?.services||{},hasDetails=Object.keys(services).length>0;
 const entries=Object.entries(services).filter(([key])=>Object.hasOwn(names,key));
 const counts=Object.fromEntries(groups.map(([key])=>[key,entries.filter(([,value])=>(Object.hasOwn(labels,value.state)?value.state:'unknown')===key).length]));
 return <section className="system health-monitor" aria-label="Trạng thái hệ thống">
  <div className="health-heading"><Activity size={15}/><strong>Trạng thái hệ thống</strong><button type="button" className="health-refresh" onClick={refresh} disabled={busy} aria-label="Làm mới trạng thái hệ thống"><RefreshCw size={15} className={busy?'spin':''}/></button></div>
  <div className="health-summary" role="status"><i className={'health-dot health-'+state}/>{failed?'Không cập nhật được trạng thái':labels[state]}</div>
  {hasDetails&&<div className="health-counts" aria-label="Thống kê dịch vụ được cấp quyền">{groups.map(([key,label])=><div key={key}><strong className={'health-count-'+key}>{failed?'—':counts[key]}</strong><span>{label}</span></div>)}</div>}
  <div className="health-footer"><time dateTime={data?.checked_at}>{data?.checked_at?'Cập nhật '+new Date(data.checked_at).toLocaleTimeString('vi-VN',{hour:'2-digit',minute:'2-digit'}):'Chưa kiểm tra'}</time>{hasDetails&&<button type="button" onClick={()=>{setOpen(v=>!v);setSelected(null)}} aria-expanded={open}>Chi tiết <ChevronDown size={13} className={open?'health-chevron-open':''}/></button>}</div>
  {hasDetails&&open&&<ul className="health-services">{entries.map(([key,value])=>{const Icon=icons[key],expanded=selected===key;return <li key={key}>
   <button type="button" className="health-service-row" aria-expanded={expanded} aria-controls={'health-detail-'+key} onClick={()=>setSelected(expanded?null:key)} title={names[key]+': '+(labels[value.state]||labels.unknown)}><Icon size={15} aria-hidden="true"/><span>{names[key]}</span><i className={'health-dot health-'+value.state} aria-label={labels[value.state]||labels.unknown}/></button>
   {expanded&&<div id={'health-detail-'+key} className="health-service-detail"><span>{labels[value.state]||labels.unknown}</span>{failed&&<small>Chưa cập nhật được · Đây là kết quả lần kiểm tra trước</small>}{typeof value.configured==='boolean'&&<small>{value.configured?'Đã cấu hình · Không đồng nghĩa đã kết nối':'Chưa cấu hình'}</small>}{value.reason&&<small>{notes[value.reason]||'Chưa đủ bằng chứng'}</small>}{value.observed_at&&<time dateTime={value.observed_at}>Ghi nhận: {new Date(value.observed_at).toLocaleTimeString('vi-VN')}</time>}</div>}
  </li>})}</ul>}
 </section>
}
