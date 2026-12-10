import assert from 'node:assert/strict';
import {readFileSync,writeFileSync,mkdtempSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
import {parseHTML} from 'linkedom';
import './fixtures/ru-localization.mjs';

const {document,window}=parseHTML('<html><body><main></main></body></html>');
// Linkedom does not implement the browser's select selection state.
Object.defineProperties(window.HTMLSelectElement.prototype,{
 selectedIndex:{get(){const n=[...this.options].findIndex(x=>x.hasAttribute('selected'));return n<0?0:n},set(n){[...this.options].forEach((x,i)=>x.toggleAttribute('selected',i===n))}},
 value:{get(){return this.options[this.selectedIndex]?.value||''},set(v){this.selectedIndex=[...this.options].findIndex(x=>x.value===v)}}
});
const esc=x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const captures=Array.from({length:65},(_,i)=>new Date(Date.UTC(2026,10,12,12,0,64-i)).toISOString().replaceAll('-','').replaceAll(':','').replace('.000Z','')+'-12345678.md');
const requests=[],errors=[],pending=new Map();let failPage=false;
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const box=document.querySelector('main');
const safeRender=(target,fn)=>{void fn().catch(e=>{
 if(e.message!=='paging offline'){errors.push(e);return}
 target.innerHTML='<button id="retry-page">retry</button>';
 target.querySelector('button').onclick=()=>safeRender(target,fn);
})};
globalThis.__frameStand={
 S:{rooms:[{key:'other',name:'Другой чат'},{key:'window-abcdef12',name:'Проект Rocket'}],agent:'Atlas',stream:'dm-window',roomName:'Новый чат'},
 LEGACY_WINDOW_KEY:'pult',WINDOW_ROOM:'window',
 isWindowRoom:x=>x==='window'||x.startsWith('window-'),esc,fmtN:String,md:esc,
 q:(selector,root)=>root.querySelector(selector),
 safeRender,
 api:async path=>{
  requests.push(path);
  if(pending.has(path))return pending.get(path).promise;
  const u=new URL(path,'http://fixture');
  if(u.pathname==='/api/shadow')return [{stream:'dm-window',captures:65,latest:captures[0]},{stream:'dm-other',captures:1,latest:captures[1]},{stream:'dm-window-abcdef12',captures:1,latest:captures[2]}];
  if(u.pathname.endsWith('/captures')){if(failPage&&u.searchParams.has('before'))throw new Error('paging offline');const index=u.searchParams.has('before')?captures.indexOf(u.searchParams.get('before'))+1:0;return captures.slice(index,index+30)}
  if(u.pathname.endsWith('/capture'))return {text:u.searchParams.get('name'),tools:[{name:'computer',description:'<script>secret()</script>',input_schema:{properties:{timeout_ms:{type:'integer'}}}}]};
  if(u.pathname.endsWith('/metrics'))return [{stream:u.pathname,ts:'synthetic'}];
  if(u.pathname.endsWith('/diff'))return {zones:[],diff:['<script>diff()</script>']};
  throw new Error(path);
 }
};
const temp=mkdtempSync(join(tmpdir(),'helene-frame-'));
try{
 let source=readFileSync(new URL('../../ui-kit/window/views/frame.ts',import.meta.url),'utf8').replace(/^import .*;\r?\n/gm,'');
 source='const {api,esc,fmtN,md,q,safeRender,S,isWindowRoom,LEGACY_WINDOW_KEY,WINDOW_ROOM}=globalThis.__frameStand;\n'+source;
 const file=join(temp,'frame.ts');writeFileSync(file,source);
 const {render,captureTime}=await import(pathToFileURL(file));
 await render(box);await tick();
 assert.match(box.textContent,/Основной чат · Atlas/);
 assert.equal(box.querySelector('[data-stream="dm-window-abcdef12"] span').firstChild.textContent,'Проект Rocket');
 assert.equal(box.querySelector('#cap-new').options.length,30);
 assert.match(box.querySelector('[data-tool="computer"]').textContent,/timeout_ms/);
 assert.equal(box.querySelectorAll('script').length,0,'schema JSON must be escaped');
 assert.match(captureTime(captures[0]),/2026/);assert.notEqual(captureTime(captures[0]),'12.11 12:01:04');
 box.querySelector('#cap-prev').click();await tick();assert.equal(box.querySelector('#cap-new').value,captures[1]);
 box.querySelector('#cap-next').click();await tick();assert.equal(box.querySelector('#cap-new').value,captures[0]);
 box.querySelector('#cap-more').click();await tick();assert.equal(box.querySelector('#cap-new').options.length,60);
 box.querySelector('#cap-more').click();await tick();assert.equal(box.querySelector('#cap-new').options.length,65);assert.equal(box.querySelector('#cap-more').hidden,true);
 const search=box.querySelector('#frame-search');search.value='другой';search.dispatchEvent(new window.Event('input'));
 assert.equal(box.querySelector('[data-stream="dm-window"]').hidden,true);
 assert.equal(box.querySelector('[data-stream="dm-other"]').hidden,false);
 // An old success and an old failure must not repaint the newly selected chat.
 const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}};
 const stalePath='/api/shadow/dm-window/capture?name='+encodeURIComponent(captures[1]);
 let stale=deferred();pending.set(stalePath,stale);
 box.querySelector('#cap-prev').click();await tick();
 box.querySelector('[data-stream="dm-other"]').click();await tick();
 stale.resolve({text:'STALE RESPONSE',tools:[]});await tick();assert.ok(!box.textContent.includes('STALE RESPONSE'));
 box.querySelector('#do-metrics').click();await tick();assert.ok(requests.at(-1).endsWith('/dm-other/metrics'));
 pending.delete(stalePath);box.querySelector('[data-stream="dm-window"]').click();await tick();
 stale=deferred();pending.set(stalePath,stale);box.querySelector('#cap-prev').click();await tick();
 box.querySelector('[data-stream="dm-other"]').click();await tick();stale.reject(new Error('old request failed'));await tick();
 assert.equal(errors.length,0);
 // A superseded top-level request must not replace the current screen with an error.
 const staleList=deferred();pending.set('/api/shadow',staleList);
 const initial=render(box);pending.delete('/api/shadow');await render(box);await tick();
 staleList.reject(new Error('old list failed'));await initial;
 assert.ok(box.querySelector('#frame-main'));
 // A missing capture is unavailable, not evidence of an old schema format.
 const currentPath='/api/shadow/dm-other/capture?name='+encodeURIComponent(captures[0]);
 pending.set(currentPath,{promise:Promise.resolve({text:'',tools:null,tools_status:'unavailable'})});
 box.querySelector('#cap-refresh').click();await tick();
 assert.match(box.querySelector('#frame-out').textContent,/Снимок недоступен/);
 pending.delete(currentPath);
 // The paging error belongs beside the unchanged action, and retry clears it.
 box.querySelector('[data-stream="dm-window"]').click();await tick();failPage=true;
 box.querySelector('#cap-more').click();await tick();
 assert.equal(box.querySelector('#cap-more').textContent,'Ещё снимки');
 assert.ok(box.querySelector('#cap-status #retry-page'));
 assert.equal(box.querySelector('#cap-new').options.length,30);
 failPage=false;box.querySelector('#retry-page').click();await tick();
 assert.equal(box.querySelector('#cap-new').options.length,60);
 assert.equal(box.querySelector('#cap-status').textContent,'');assert.equal(errors.length,0);
 await render(box,'window-1234');
 assert.match(box.querySelector('#frame-main').textContent,/захватов нет/);
 assert.equal(box.querySelectorAll('[data-stream]').length,3);
 await render(box,'other');await tick();
 assert.equal(box.querySelector('[aria-current="true"]').dataset.stream,'dm-other');
 console.log('frame-navigation: names, selection, paging, local time, schemas, unavailable captures, escaping, stream metrics and racing success/failure PASS');
}finally{delete globalThis.__frameStand;rmSync(temp,{recursive:true,force:true})}
