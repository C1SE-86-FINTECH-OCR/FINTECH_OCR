// Uses an already installed Playwright driver/browser; never installs or downloads.
import {pathToFileURL} from 'node:url';
if(!process.env.PLAYWRIGHT_CORE_MODULE)throw Error('BLOCKED: set PLAYWRIGHT_CORE_MODULE to existing playwright-core/index.mjs');
const {webkit}=await import(pathToFileURL(process.env.PLAYWRIGHT_CORE_MODULE));
const browser=await webkit.launch({headless:true});
let cases=0;
try{
 for(const role of ['employee','accountant','admin'])for(const theme of ['light','dark'])for(const width of [390,1440]){
  const context=await browser.newContext({viewport:{width,height:844},isMobile:width<768,hasTouch:width<768});
  const page=await context.newPage();
  const routes=['/invoices/1?review=1','/invoices/1?review=1&pdf=1','/invoices/1?review=1&image=1'];
  if(role==='employee')routes.push('/upload');
  for(const route of routes){
   await page.goto('http://127.0.0.1:5173/tests/mobileResponsive.browser.html?'+new URLSearchParams({role,theme,route}));
   await page.waitForFunction(()=>window.mobileProbe?.().rendered,null,{timeout:20000});
   await page.waitForSelector(route==='/upload'?'input[capture="environment"]':'[data-field="total_amount"] input',{state:'attached'});
   const interactions=await page.evaluate(()=>window.mobileInteractions());
   if(role==='employee' && width<768 && route!=='/upload'){
    await page.setViewportSize({width,height:430});
    await page.locator('[data-field="total_amount"] input').focus();
    const save=page.locator('.invoice-save-bar .btn-primary');
    await save.scrollIntoViewIfNeeded();
    const reachable=await save.evaluate(button=>{
     const box=button.getBoundingClientRect(),target=document.elementFromPoint(box.x+box.width/2,box.y+box.height/2);
     return box.top>=0 && box.bottom<=innerHeight && (target===button || button.contains(target));
    });
    if(!reachable)throw Error('Save button obscured in reduced keyboard viewport');
    await page.setViewportSize({width,height:844});
   }
   const result=await page.evaluate(()=>window.mobileProbe());
   if(result.overflow || result.errors.length || Object.values(interactions).some(value=>value!==true))
    throw Error(JSON.stringify({role,theme,width,route,result,interactions}));
   cases++;
  }
  await context.close();
  console.log(JSON.stringify({engine:'webkit',role,theme,width,cases}));
 }
 console.log(JSON.stringify({engine:'webkit',cases,failures:0,fixtureOnly:true,realApiRequests:0}));
}finally{await browser.close();}
