// Build desk/app first. Run with PLAYWRIGHT_MODULE pointing at Playwright's
// index.mjs and optional CHROMIUM_EXECUTABLE; output directory is argv[2].
// Uses only synthetic loopback fixtures, no installed profile or model calls.
import assert from 'node:assert/strict';
import {mkdir,readFile,writeFile} from 'node:fs/promises';
import {resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
import {ready,close,extendFixture} from '../fixtures/ui-session-server.mjs';

const {chromium}=await import(process.env.PLAYWRIGHT_MODULE
  ?pathToFileURL(resolve(process.env.PLAYWRIGHT_MODULE)).href:'playwright');
const output=resolve(process.argv[2]||'window-retention-evidence');
await mkdir(output,{recursive:true});
const url=await ready;
let n=0,reads=0;
const id=i=>'run-20261210T120000Z-'+i.toString(16).padStart(8,'0');
const firstRun=`/api/run/${id(1)}`,firstResult=`${firstRun}/result/result-0000`;
let runReads=0,resultReads=0;
const ru=JSON.parse(await readFile(new URL('../../../lang/ru.json',import.meta.url),'utf8'));
const chat=Array.from({length:60},(_,j)=>[
 {timestamp:new Date(1700000000000+j*10000).toISOString(),outgoing:false,source_id:'note:'+j,sender_name:'Owner',text:'Question '+j},
 {timestamp:new Date(1700000000000+j*10000+5000).toISOString(),outgoing:true,sender_name:'Hélène',text:'Reply '+id(j+1),delivery_key:'telegram-outbox:'+id(j+1)+':tool:reply'}]).flat();
const payload=Array.from({length:4000},(_,i)=>'row '+i+' synthetic evidence stays available\n').join('');
const model=(key,i,suffix='')=>key+' step '+i+' '+payload.slice(0,32768)+suffix;
const seen=new Set(),fullReads=new Set();
extendFixture(undefined,undefined,async path=>{
 const p=new URL(path,'http://fixture').pathname;
 if(p==='/api/state')return {agent:'Fixture',owner:'Owner',level:'ok',runner:{alive:true,busy:false,run:'',since:0},activity:null,brain:{configured:true},relay:{used:false,authorized:true},telegram:{enabled:false},alarms:[],anatomy:true};
 if(p==='/api/runs')return [];
 if(p==='/api/chats')return [{peer_id:'window',title:'Window',kind:'window',messages:120,mtime_ns:1}];
 if(p==='/api/chat/window')return chat;
 if(p.startsWith('/api/chat-turns/'))return [];
 if(p==='/api/forge/tasks')return {active:[],recent:[],next_cursor:null};
 if(p==='/api/phone/activity')return {reviewers:[],recent_reviewers:[]};
 if(p.startsWith('/api/run/')){
   const key=p.split('/')[3];
   if(p.includes('/result/')){
     fullReads.add(key);
     const suffix=p===firstResult && ++resultReads===2?' (new result)':'';
     return {run_id:key,result_id:p.split('/').at(-1),text:payload+key+suffix,complete:true};
   }
   seen.add(key);reads++;
   if(p===firstRun && ++runReads===2)throw Object.assign(Error('Missing run'),{status:404});
   const suffix=p===firstRun && runReads===3?' (new detail)':'';
   return {id:key,manifest:{id:key,status:'done',event_seq:25,chat_id:'window'},iterations:Array.from({length:4},(_,i)=>({seq:i+1,model:'fixture',status:'completed',text:model(key,i,suffix),tools:[{tool:'read',args:{path:'fixture.txt'},result:{head:payload.slice(0,2000),truncated:true,result_id:'result-000'+i}}]}))};
 }
});
const browser=await chromium.launch({headless:true,
  ...(process.env.CHROMIUM_EXECUTABLE?{executablePath:process.env.CHROMIUM_EXECUTABLE}:{})});
try{
 const context=await browser.newContext({locale:'ru-RU',viewport:{width:1280,height:900}}),page=await context.newPage(),errors=[];
 page.on('pageerror',error=>errors.push(String(error)));page.setDefaultTimeout(8000);
 await page.route('**/*',r=>r.request().url().startsWith(url)||r.request().url().startsWith('data:')?r.continue():r.abort());
 const cdp=await context.newCDPSession(page);await cdp.send('Performance.enable');
 const samples=[];
 async function sample(){await cdp.send('HeapProfiler.collectGarbage');
 const m=Object.fromEntries((await cdp.send('Performance.getMetrics')).metrics.map(v=>[v.name,v.value]));
 const s={n,reads,unique:seen.size,uniqueFull:fullReads.size,heapMiB:+(m.JSHeapUsedSize/2**20).toFixed(2),nodes:m.Nodes,listeners:m.JSEventListeners,cards:await page.locator('.turn-activity').count(),msgs:await page.locator('.feed .msg').count(),opened:await page.locator('.turn-activity[open]').count()};
 console.log(s);samples.push(s);await writeFile(resolve(output,'history.json'),JSON.stringify(samples,null,2));
 assert.equal(s.cards,60);assert.equal(s.msgs,120);assert.equal(s.opened,0);}
 await page.goto(url); await page.locator('.turn-activity').nth(59).waitFor();
 const cardFor=i=>page.locator('.turn-activity[data-run="'+id(i)+'"] > summary');
 async function check(i,retry=false){const key=id(i);const card=cardFor(i);
 await card.click();const steps=page.locator('#panel .activity-steps-raw:not(.worker-calls) > details');
 await steps.nth(7).waitFor();await steps.nth(0).locator('summary').click();await steps.nth(0).locator('pre:not(:empty)').waitFor();
 assert.equal(JSON.parse(await steps.nth(0).locator('pre').textContent()).text,model(key,0,retry?' (new detail)':''));
 await steps.nth(0).locator('summary').click();await steps.nth(1).locator('summary').click();
 const evidence=steps.nth(1).locator('pre').filter({hasText:'row 3999 synthetic evidence stays available'});await evidence.waitFor();assert.equal(JSON.parse(await evidence.textContent()).result.full,payload+key+(retry?' (new result)':''));
 await steps.nth(1).locator('summary').click();await card.click();await steps.first().waitFor({state:'detached'});}
 await sample();for(n=1;n<=60;++n){await check(n);if(n%10===0)await sample();}
 n=60;await page.waitForTimeout(27000);await sample();
 assert.deepEqual([runReads,resultReads],[1,1]);
 await cardFor(1).click();
 const empty=page.locator('#panel .activity-empty');
 const missing=ru['turn_activity.run_unavailable'];
 await empty.filter({hasText:missing}).waitFor();
 await page.screenshot({path:resolve(output,'missing.png')});
 // A run event reloads rooms. Their DOM is replaced after turnActivity.sync().
 const oldRoom=await page.locator('.room-select').first().elementHandle();
 assert.ok((await fetch(`${url}/__fixture/set`,{method:'POST',body:'{}'})).ok);
 await page.waitForFunction(room=>!room.isConnected,oldRoom);
 await page.screenshot({path:resolve(output,'after-sync.png')});
 assert.equal(await empty.innerText(),missing,'sync must preserve the read failure');
 assert.equal(await empty.isVisible(),true);
 assert.equal(await page.locator('#panel .activity-steps-raw > details').count(),0);
 assert.deepEqual([runReads,resultReads],[2,1]);
 await cardFor(1).click();
 await empty.filter({hasText:ru['turn_activity.no_steps']}).waitFor();
 await check(1,true);
 assert.deepEqual([runReads,resultReads],[3,2]);
 assert.deepEqual(errors,[]);assert.equal(seen.size,60);assert.equal(fullReads.size,60);
 console.log('Reopened first history after 60, 404, sync and retry.',{firstRun,runReads,firstResult,resultReads});
 await page.screenshot({path:resolve(output,'history.png')});
 const late=samples.filter(s=>s.n>=30);assert.ok(late.at(-1).nodes<8000);assert.ok(Math.max(...late.map(s=>s.heapMiB))-Math.min(...late.map(s=>s.heapMiB))<3,'heap keeps growing after 30 even with constant history');
 await writeFile(resolve(output,'PASS.json'),JSON.stringify(samples));
}finally{await browser.close();await close();}
