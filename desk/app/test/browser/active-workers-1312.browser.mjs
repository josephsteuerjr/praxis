// Run with the built window, local frame fixture, and a disposable browser profile.
import assert from 'node:assert/strict';
import { mkdir, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { ready, close, extendFixture } from '../fixtures/ui-session-server.mjs';
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE
  ? pathToFileURL(resolve(process.env.PLAYWRIGHT_MODULE)).href : 'playwright');
const out = resolve(process.argv[2]);
await mkdir(out, { recursive: true });
const before = process.argv.includes('--before');
const url = await ready;
const a = 'run-20261212T143505Z-00000001', b = 'run-20261212T143506Z-00000002';
const now = Date.now(), iso = d => new Date(now+d).toISOString();
let run=a, phase='model', tool='', seq=3, reply=false, ended='', fail=false, epoch=1, late=false;
let workers=['agent-aaa','agent-bbb'], more=false;
const older = Array.from({length:28},(_,i)=>({outgoing:i%2===1, text:'Сообщение '+(i+1),timestamp:iso(-50000+i*1000)}));
const base = [...older, {source_id:'question1',text:'Проверь, как проходит сборка.',timestamp:iso(-3000)},
  {outgoing:true,text:'Проверяю тесты интерфейса.',timestamp:iso(-2000),delivery_key:'telegram-outbox:'+a+':tool:reply'}];
let archive=base;
const sleep = n=>new Promise(r=>setTimeout(r,n));
const pulse=async()=>fetch(url+'/__fixture/set',{method:'POST',body:JSON.stringify({run}),headers:{'Content-Type':'application/json'}});
const idFor = id=>id===a?'question1':'question2';
extendFixture(undefined, async path=>path==='/config.js'?{type:'text/javascript',bytes:''}:undefined, async path=>{
  const { pathname:p, searchParams:q }=new URL(path,url);
  if(p==='/api/state') return {agent:'Hélène',owner:'Егор',level:ended?'ok':'live',phrase:'На связи',action:null,
    runner:{alive:true,busy:!ended,run:ended?'':run,since:(now+(run===a?-2500:0))/1000,pid:4100,source_id:idFor(run),age_s:0,ever:true},
    activity:ended?null:{run_id:run,phase,tool,chat_id:'window',kind:'chat_turn',event_seq:seq},
    brain:{configured:true,model:'fixture',base_url:''},relay:{used:false},telegram:{enabled:false},alarms:[],anatomy:true};
  if(p==='/api/chats')return ['window','alpha'].map(peer_id=>({peer_id,title:peer_id,kind:peer_id==='window'?'window':'telegram',messages:archive.length,mtime_ns:Date.now()*1e6}));
  if(p==='/api/chat/window')return archive;
  if(p==='/api/chat/alpha')return [{text:'Другая комната',timestamp:iso(0)}];
  if(p==='/api/runs'&&ended==='paused')return [{id:run,status:ended,kind:'chat_turn',chat_id:'window',
    created_at:iso(0),road_wait:{attempt:3,limit:10,not_before:iso(95000),family:'empty_response'}}];
  if(p==='/api/runs')return [{id:run,status:ended||'running',kind:'chat_turn',chat_id:'window',created_at:iso(run===a?-2500:0)}];
  if(p.startsWith('/api/run/')){
    const id=p.split('/')[3];
    return {id,manifest:{status:id===a&&run===b?'done':ended||'running',chat_id:'window',created_at:iso(id===a?-2500:0),event_seq:seq},
      iterations:[{call_id:'step1',status:'completed',tools:[{tool:'edit',args:{path:'desk/app/src/main.ts'},call_id:'tool1',status:id===b?'running':'received',result:id===b?null:{head:'ok'}}]},
        ...(id===b&&reply?[{call_id:'step2',tools:[{tool:'reply',args:{text:'Результат только в чате.'},call_id:'tool2'}]}]:[])]};
  }
  if(p==='/api/forge/live'){
    if(fail)throw Object.assign(Error('read failure'),{status:503});
    return {workers:workers.map(id=>({task_id:'code-'+id.slice(-3),id,generation:'g'+epoch,role:'worker',model:'fixture',birth:epoch}))};
  }
  if(p==='/api/forge/events'){
    const unit=q.get('unit_id'), generation=q.get('generation'), start=Number(q.get('after_seq'));
    assert.equal(q.get('task_id'),'code-'+unit.slice(-3));
    const name=unit==='agent-aaa'?'inspect':'run_command';
    const rows=[{kind:'tool_start',input_ref:{sha256:'a'.repeat(64)}},{kind:'tool_dispatch'},...(more?[{kind:'tool_result',outcome:'confirmed',output_ref:{sha256:'b'.repeat(64)}}]:[]),
      ...(more&&unit==='agent-aaa'?[{kind:'tool_start'}, {kind:'tool_not_admitted'}]:[])].map((r,i)=>({...r,tool:name,call_id:'same',seq:i+1,generation,iteration:2}));
    if(unit==='agent-aaa'&&late)await sleep(1300);
    return {events:rows.slice(start),generation,next_offset:rows.length*100,next_after_seq:rows.length,has_more:false};
  }
  if(p==='/api/forge/payload')return {sha256:q.get('sha256'),text:'<literal> '+q.get('unit_id'),next_offset:null};
});
const browser=await chromium.launch({headless:true,...(process.env.CHROMIUM_EXECUTABLE?{executablePath:process.env.CHROMIUM_EXECUTABLE}:{})});
const page=await browser.newPage({viewport:{width:1360,height:840}});
page.setDefaultTimeout(7500);
const errors=[], report={errors};
page.on('pageerror',err=>errors.push(String(err)));
const shot=name=>page.screenshot({path:resolve(out,name+'.png')});
const read=()=>page.locator('.turn-activity:not([hidden])').evaluateAll(ns=>ns.map(n=>[n.previousElementSibling?.querySelector('.msg-body')?.textContent,n.querySelector('summary').textContent]));
try {
  await page.goto(url);
  const step=page.locator('#panel .activity-steps-raw summary').first();
  await step.waitFor();
  await step.hover();
  report.hover=await step.evaluate(n=>getComputedStyle(n).textDecorationLine);
  await shot('01-hover');
  await page.evaluate(()=>{
    window.framesSeen=[];
    function sample(){
      const live=[...document.querySelectorAll('.turn-activity[data-live="true"]:not([hidden])')];
      window.framesSeen.push(live.map(node=>node.previousElementSibling?.querySelector('.msg-body')?.textContent));
      window.frameTicket=requestAnimationFrame(sample);
    }
    sample();
  });
  run=b;phase='tool';tool='edit';seq=4;
  await pulse();
  await sleep(350);
  archive=[...base,{source_id:'question2',text:'Теперь проверь и работу субагентов.',timestamp:iso(-200)}];
  await pulse();
  await sleep(1350);
  report.afterNew=await read();
  await shot('02-new');
  if(!before) {
    assert.equal(report.hover,'none');
    assert.deepEqual(report.afterNew,[['Проверяю тесты интерфейса.','Выполнено'],['Теперь проверь и работу субагентов.','Редактирование desk/app/src/main.ts']]);
    const choices=page.locator('.worker-choice');
    const calls=page.locator('.worker-calls summary');
    await choices.nth(1).waitFor();
    late=true;
    await choices.first().click();
    await choices.last().click();
    await calls.filter({hasText:'run_command'}).waitFor();
    await calls.first().click();
    await page.locator('.worker-calls button').first().click();
    await page.waitForFunction(()=>document.querySelector('.worker-calls')?.textContent.includes('<literal> agent-bbb'));
    await page.waitForTimeout(1500);
    assert.equal(await calls.count(),1);
    assert.match(await calls.first().textContent(),/run_command/);
    assert.equal(await page.locator('.worker-calls literal').count(),0);
    await shot('03-calls');
    more=true;
    await calls.filter({hasText:'Выполнено'}).waitFor();
    assert.equal(await page.locator('.worker-calls details[open]').count(),1);
    assert.equal(await page.locator('#panel > :not([hidden]) .activity-steps-raw:not(.worker-calls):visible').count(),0);
    await calls.first().hover();
    await page.keyboard.press('Shift+Tab');
    await calls.first().focus();
    assert.equal(await calls.first().evaluate(n=>getComputedStyle(n).textDecorationLine),'none');
    assert.notEqual(await calls.first().evaluate(n=>getComputedStyle(n).outlineStyle),'none');
    late=false;
    await choices.first().click();
    await calls.filter({hasText:'inspect'}).first().waitFor();
    await calls.filter({hasText:'отказ'}).waitFor();
    assert.equal(await calls.count(),2);
    report.refused=true;
    workers=['agent-bbb'];
    await page.waitForFunction(()=>document.querySelectorAll('.worker-choice').length===1);
    assert.equal(await calls.count(),0);
    await step.waitFor();
    await shot('04-retired');
    fail=true;
    await page.getByText('Не удалось проверить активных субагентов').waitFor();
    assert.equal(await choices.count(),0);
    fail=false; workers=[];
    await page.getByText('Не удалось проверить активных субагентов').waitFor({state:'hidden'});
    assert.equal(await page.locator('.active-workers:visible').count(),0);
    report.agents=true;
    reply=true;tool='reply';seq=7;await pulse();
    const live=page.locator('.turn-activity[data-live="true"] > summary');
    await live.filter({hasText:'Ответ'}).waitFor();
    await live.click();
    await page.locator('.turn-activity[data-live="true"] .activity-steps div').filter({hasText:'Ответ'}).waitFor();
    const prior=await read();
    run=a;phase='model';seq=2;await pulse();
    await sleep(350);
    assert.deepEqual(await read(),prior);
    const frames=await page.evaluate(()=>{cancelAnimationFrame(window.frameTicket);return window.framesSeen;});
    const firstNew=frames.findIndex(f=>f.includes('Теперь проверь и работу субагентов.'));
    assert.ok(firstNew>=0 && frames.length>10);
    assert.ok(frames.every(f=>f.length<=1),'two live statuses in a single frame');
    assert.ok(frames.slice(firstNew).every(f=>!f.length||f[0]==='Теперь проверь и работу субагентов.'),'stale anchor');
    report.motion={frames:frames.length,firstNew};
    run=b;phase='tool';seq=8;await pulse();
    await page.locator('#view').evaluate(el=>el.scrollTop=278);
    await sleep(700);
    const top=()=>page.locator('#view').evaluate(el=>el.scrollTop);
    const saved=await top();
    assert.ok(saved>100 && saved<400);
    await page.locator('.room[data-key="alpha"] .room-select').click();
    await page.getByText('Другая комната').waitFor();
    assert.equal(await live.count(),0);
    await page.locator('.room[data-key="window"] .room-select').click();
    await live.waitFor();
    await sleep(500);
    assert.ok(Math.abs((await top())-saved)<3, 'room scroll '+await top());
    await page.reload();
    await live.waitFor();
    await sleep(650);
    assert.ok(Math.abs((await top())-saved)<3, 'reload scroll '+await top());
    report.restored=await top();
    await page.locator('#view').evaluate(el=>el.scrollTop=el.scrollHeight);
    archive=[...archive,{outgoing:true,text:'Результат только в чате.',timestamp:iso(200),delivery_key:'telegram-outbox:'+b+':tool:reply'}];
    await pulse();
    await page.getByText('Результат только в чате.',{exact:true}).waitFor();
    await sleep(550);
    assert.deepEqual((await read()).at(-1),['Результат только в чате.','Ответ']);
    await shot('05-reply');
    ended='cancelled'; await pulse();
    await page.locator('.turn-activity > summary').filter({hasText:'Отменено'}).waitFor();
    assert.equal(await live.count(),0);
    await shot('06-cancelled');
    report.cancelled=true;
    ended='paused'; await pulse();
    await page.locator('.road-wait').waitFor();
    report.retry=await page.locator('.road-wait').textContent();
    assert.match(report.retry,/пустой ответ.*3 из 10.*[0-9]{2}:[0-9]{2}/);
    await shot('07-wait');
  }
} finally {
  await shot('last');
  await writeFile(resolve(out,'report.json'),JSON.stringify(report,null,2));
  await browser.close(); await close();
}
assert.deepEqual(errors,[]);
console.log(JSON.stringify(report));
