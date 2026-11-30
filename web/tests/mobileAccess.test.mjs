import test from 'node:test';
import assert from 'node:assert/strict';
import {resolveApiRoot} from '../src/apiRoot.js';
import {createRequire} from 'node:module';
import fs from 'node:fs';
import path from 'node:path';
const require=createRequire(import.meta.url);
const {buildSync}=require('esbuild');
const Module=require('node:module');
const React=require('react'),{renderToStaticMarkup}=require('react-dom/server');

test('Public phones always use same-origin API even with desktop localhost env',()=>{
  for(const value of ['http://localhost:8000/api/v1','http://127.0.0.1:8000/api/v1','https://other.example/api/v1','//other.example'])
    assert.equal(resolveApiRoot(value,{hostname:'ocr.example.com'}),'/api/v1');
  assert.equal(resolveApiRoot('http://localhost:8000/api/v1',{hostname:'127.0.0.1'}),'http://localhost:8000/api/v1');
  assert.equal(resolveApiRoot('',{hostname:'localhost'}),'/api/v1');
  assert.equal(resolveApiRoot('javascript:alert(1)',{hostname:'localhost'}),'/api/v1');
});

test('Camera is opt-in, rear-facing and uses the same file callback without auto upload',()=>{
  const entry=path.resolve('src/MobileCapture.jsx');
  const output=buildSync({entryPoints:[entry],bundle:true,write:false,platform:'node',format:'cjs',external:['react']});
  const module=new Module(entry);module.filename=entry;module.paths=Module._nodeModulePaths(process.cwd());module._compile(output.outputFiles[0].text,entry);
  const html=renderToStaticMarkup(React.createElement(module.exports.default,{onFiles:()=>{},disabled:true}));
  assert.ok(html.includes('capture="environment"'));assert.ok(html.includes('image/jpeg,image/png'));
  assert.ok(html.includes('disabled=""'));assert.ok(!html.includes('getUserMedia'));
});

test('Mobile styles are scoped and source keeps both upload/chat camera entry points',()=>{
  const css=fs.readFileSync('src/mobile.css','utf8');
  assert.ok(css.includes('@media(max-width:1024px)'));assert.ok(css.includes('minmax(0,1fr)'));
  for(const source of ['src/App.jsx','src/UploadPage.jsx'])assert.ok(fs.readFileSync(source,'utf8').includes('<MobileCapture'));
  assert.ok(!css.includes('body{overflow-x:hidden'));
});


test('Health monitor polls only the authorized cached endpoint, aborts and cleans up',()=>{
 const source=fs.readFileSync('src/SystemHealth.jsx','utf8');
 assert.ok(source.includes("api('/system/health'"));
 assert.ok(source.includes('setInterval(refresh,60000)'));
 assert.ok(source.includes('document.hidden'));
 assert.ok(source.includes('controller.abort(),5000'));
 assert.ok(source.includes('clearInterval(timer)'));
 assert.ok(source.includes('aria-expanded={open}'));
 assert.ok(!source.includes('/chatbot/status'));
 assert.ok(fs.readFileSync('src/api.js','utf8').includes('headers:h,signal'));
});
