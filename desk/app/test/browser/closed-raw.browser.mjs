// Build desk/app first. Run with PLAYWRIGHT_MODULE pointing at Playwright's
// index.mjs and optional CHROMIUM_EXECUTABLE; output directory is argv[2].
// Uses only synthetic loopback fixtures, no installed profile or model calls.
import assert from 'node:assert/strict';
import {mkdir,writeFile} from 'node:fs/promises';
import {resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
import {ready,close,extendFixture} from '../fixtures/ui-session-server.mjs';

const {chromium}=await import(process.env.PLAYWRIGHT_MODULE
  ?pathToFileURL(resolve(process.env.PLAYWRIGHT_MODULE)).href:'playwright');
const output=resolve(process.argv[2]||'window-retention-evidence');
await mkdir(output,{recursive:true});
const url=await ready;
let n=0,reads=0,firstReads=0;
const id=i=>'run-20261210T120000Z-'+i.toString(16).padStart(8,'0');
const firstResult=`/api/run/${id(1)}/result/result-0001`;
const chat=Array.from({length:60},(_,j)=>[
 {timestamp:new Date(1700000000000+j*10000).toISOString(),outgoing:false,source_id:'note:'+j,sender_name:'Owner',text:'Question '+j},
 {timestamp:new Date(1700000000000+j*10000+5000).toISOString(),outgoing:true,sender_name:'Hélène',text:'Reply '+id(j+1),delivery_key:'telegram-outbox:'+id(j+1)+':tool:reply'}]).flat();
const payload=Array.from({length:4000},(_,i)=>'row '+i+' synthetic evidence stays available\n').join('');
const model=(key,i)=>key+' step '+i+' '+payload.slice(0,32768);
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
     fullReads.add(p);
     const suffix=p===firstResult && ++firstReads===2?' (new result)':'';
     return {run_id:key,result_id:p.split('/').at(-1),text:payload+p.split('/').at(-1)+suffix,complete:true};
   }
   seen.add(key);reads++;
   return {id:key,manifest:{id:key,status:'done',event_seq:25,chat_id:'window'},iterations:Array.from({length:60},(_,i)=>({seq:i+1,model:'fixture',status:'completed',text:model(key,i),tools:[{tool:'read',args:{path:'fixture.txt'},result:{head:payload.slice(0,2000),truncated:true,result_id:'result-'+String(i+1).padStart(4,'0')}}]}))};
 }
});
const browser=await chromium.launch({headless:true,
  ...(process.env.CHROMIUM_EXECUTABLE?{executablePath:process.env.CHROMIUM_EXECUTABLE}:{})});
try{
 const context=await browser.newContext({viewport:{width:1280,height:900}}),page=await context.newPage(),errors=[];
 page.on('pageerror',error=>errors.push(String(error)));page.setDefaultTimeout(8000);
 await page.route('**/*',r=>r.request().url().startsWith(url)||r.request().url().startsWith('data:')?r.continue():r.abort());
 const cdp=await context.newCDPSession(page);await cdp.send('Performance.enable');
 const samples=[];
 async function sample(){await cdp.send('HeapProfiler.collectGarbage');
 const m=Object.fromEntries((await cdp.send('Performance.getMetrics')).metrics.map(v=>[v.name,v.value]));
 const s={n,reads,unique:seen.size,uniqueFull:fullReads.size,heapMiB:+(m.JSHeapUsedSize/2**20).toFixed(2),nodes:m.Nodes,listeners:m.JSEventListeners,cards:await page.locator('.turn-activity').count(),msgs:await page.locator('.feed .msg').count(),rawRetained:await page.locator('#panel details:not([open])>pre:not(:empty)').count(),opened:await page.locator('.turn-activity[open]').count()};
 console.log(s);samples.push(s);await writeFile(resolve(output,'raw.json'),JSON.stringify(samples,null,2));
 assert.equal(s.cards,60);assert.equal(s.msgs,120);assert.equal(s.opened,1);}
 await page.goto(url); await page.locator('.turn-activity').nth(59).waitFor();
 await page.locator('.turn-activity[data-run="'+id(1)+'"] > summary').click();
 const steps=page.locator('#panel .activity-steps-raw:not(.worker-calls) > details');await steps.nth(119).waitFor();
 async function check(i,suffix=''){const el=steps.nth(i*2-1);await el.locator('summary').click();
 const evidence=el.locator('pre').filter({hasText:'row 3999 synthetic evidence stays available'});
 await evidence.waitFor();assert.equal(JSON.parse(await evidence.textContent()).result.full,payload+'result-'+String(i).padStart(4,'0')+suffix);
 await el.locator('summary').click();await evidence.waitFor({state:'hidden'});await el.locator('pre:empty').waitFor({state:'attached'});}
 await sample();for(n=1;n<=60;++n){await check(n);if(n%10===0)await sample();}
 n=60;await page.waitForTimeout(27000);await sample();
 assert.equal(firstReads,1);await check(1,' (new result)');assert.equal(firstReads,2);
 assert.deepEqual(errors,[]);assert.equal(seen.size,1);assert.equal(fullReads.size,60);
 console.log('Reopened first raw result after 60.',{firstResult,firstReads});
 await page.screenshot({path:resolve(output,'raw.png')});
 const late=samples.filter(s=>s.n>=30);assert.ok(late.at(-1).nodes<8000);assert.ok(Math.max(...late.map(s=>s.heapMiB))-Math.min(...late.map(s=>s.heapMiB))<3,'heap keeps growing after 30 even with constant history');
 await writeFile(resolve(output,'PASS.json'),JSON.stringify(samples));
}finally{await browser.close();await close();}
