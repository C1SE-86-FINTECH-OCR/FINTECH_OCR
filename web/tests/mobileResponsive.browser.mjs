// Real headless Chrome layout checks with isolated browser/API fixtures.
import {spawn} from 'node:child_process';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
const chrome=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe';
const reviewOnly=process.argv.includes('--invoice-review');
const pdfOnly=process.argv.includes('--pdf-only')||process.env.MOBILE_PDF_ONLY==='1';
if((await fetch('http://127.0.0.1:5173/tests/mobileResponsive.browser.html')).status!==200)throw new Error('Cần Vite 5173 phục vụ browser fixture trước khi kiểm thử');
const profile=await fs.mkdtemp(path.join(os.tmpdir(),'fintech-mobile-ui-'));
const processChrome=spawn(chrome,['--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check','--remote-debugging-port=0',`--user-data-dir=${profile}`,'about:blank'],{stdio:'ignore'});
let ws,sequence=0;const waiting=new Map();
const pause=ms=>new Promise(r=>setTimeout(r,ms));
try{
 let port;
 for(let i=0;i<100;i++){try{port=Number((await fs.readFile(path.join(profile,'DevToolsActivePort'),'utf8')).split('\n')[0]);break}catch{await pause(100)}}
 if(!port)throw new Error('Chrome DevTools không sẵn sàng');
 const version=await(await fetch(`http://127.0.0.1:${port}/json/version`)).json();
 ws=new WebSocket(version.webSocketDebuggerUrl);await new Promise((r,j)=>{ws.onopen=r;ws.onerror=j});
 ws.onmessage=event=>{const message=JSON.parse(event.data);if(waiting.has(message.id)){const pending=waiting.get(message.id);waiting.delete(message.id);message.error?pending.reject(Error(message.error.message)):pending.resolve(message.result)}};
 const call=(method,params={},sessionId)=>new Promise((resolve,reject)=>{const id=++sequence;waiting.set(id,{resolve,reject});ws.send(JSON.stringify({id,method,params,...sessionId?{sessionId}:{}}))});
 const target=await call('Target.createTarget',{url:'about:blank'}),{sessionId}=await call('Target.attachToTarget',{targetId:target.targetId,flatten:true});
 const page=(method,params={})=>call(method,params,sessionId);
 await page('Page.enable');await page('Runtime.enable');
 const results=[],failures=[];
 for(const role of ['employee','accountant','admin'])for(const theme of ['light','dark'])for(const width of [360,390,414,768,1024,1440]){
  await page('Emulation.setDeviceMetricsOverride',{width,height:900,deviceScaleFactor:1,mobile:width<768});
  const routes=reviewOnly?['/invoices/1?review=1','/invoices/1?review=1&pdf=1','/invoices/1?review=1&image=1']:pdfOnly?['/invoices/1?pdf=1']:['/login','/','/invoices','/invoices/1','/schedule','/travel','/ranking','/chat','/finance','/messages','/notifications','/profile','/tax-fixture'];
  if(!pdfOnly&&!reviewOnly){if(role==='employee')routes.push('/upload');else routes.push('/approvals','/reports');if(role==='admin')routes.push('/users','/audit')}
  for(const route of routes){
   await page('Page.navigate',{url:`http://127.0.0.1:5173/tests/mobileResponsive.browser.html?${new URLSearchParams({role,theme,route})}`});
   let result;
   for(let i=0;i<100;i++){
    await pause(40);
    try{const response=await page('Runtime.evaluate',{expression:'window.mobileProbe?.()',returnByValue:true});result=response.result.value;if(result?.errors?.length)break;if(result?.rendered){await pause(100);result=(await page('Runtime.evaluate',{expression:'window.mobileProbe()',returnByValue:true})).result.value;break}}catch{}
   }
   if(result?.rendered&&!result.errors?.length){
    const interaction=await page('Runtime.evaluate',{expression:'window.mobileInteractions()',awaitPromise:true,returnByValue:true});
    result.interactions=interaction.result.value;
    const interactionFailed=interaction.exceptionDetails||Object.values(result.interactions||{}).some(value=>value!==true);
    const measured=await page('Runtime.evaluate',{expression:'window.mobileProbe()',returnByValue:true});result={...result,...measured.result.value,interactions:result.interactions};
    if(interactionFailed)result.errors.push('Mobile interaction failed');
   }
   if(!result?.rendered||result.overflow||result.errors?.length){const failure=result||{role,theme,width,route,error:'not rendered'};failures.push(failure);console.log(JSON.stringify({failure}))}
   results.push(result);
  }
  console.log(JSON.stringify({role,theme,width,cases:results.length,failures:failures.length}));
 }
 console.log(JSON.stringify({fixtureOnly:true,cases:results.length,failures,realApiRequests:0}));
 process.exitCode=failures.length?1:0;
}finally{
 // Close Chrome gracefully so its child processes release Windows profile locks.
 if(ws?.readyState===WebSocket.OPEN)ws.send(JSON.stringify({id:++sequence,method:'Browser.close'}));
 if(processChrome.exitCode===null)await new Promise(resolve=>{
  const timeout=setTimeout(resolve,8000);
  processChrome.once('exit',()=>{clearTimeout(timeout);resolve()});
 });
 ws?.close();if(processChrome.exitCode===null)processChrome.kill();await pause(700);
 const resolvedProfile=path.resolve(profile);
 if(path.dirname(resolvedProfile)!==path.resolve(os.tmpdir())||!path.basename(resolvedProfile).startsWith('fintech-mobile-ui-'))throw Error('Unsafe temporary profile path');
 await fs.rm(resolvedProfile,{recursive:true,force:true,maxRetries:20,retryDelay:500});
}
