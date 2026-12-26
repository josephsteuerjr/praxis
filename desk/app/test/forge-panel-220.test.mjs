import './fixtures/ru-localization.mjs';
// Executes the real production Forge panel, with deterministic DOM/transport.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import {webcrypto} from 'node:crypto';

import {parseHTML} from 'linkedom';
const {document,HTMLElement,Event:DOMEvent}=parseHTML('<html><body></body></html>');
Object.defineProperty(HTMLElement.prototype,'tag',{get(){return this.localName;}});
Object.defineProperty(HTMLElement.prototype,'open',{get(){return this.hasAttribute('open');},set(v){this.toggleAttribute('open',v);}});
HTMLElement.prototype.emit=async function(name){this.dispatchEvent(new DOMEvent(name));};
function Element(tag){return document.createElement(tag);}
const visibilityListeners=new Set();
const add=document.addEventListener.bind(document),remove=document.removeEventListener.bind(document);
document.addEventListener=(name,fn)=>{if(name==='visibilitychange')visibilityListeners.add(fn);add(name,fn);};
document.removeEventListener=(name,fn)=>{if(name==='visibilitychange')visibilityListeners.delete(fn);remove(name,fn);};
const moduleURL=source=>'data:text/javascript;base64,'+Buffer.from(stripTypeScriptTypes(source)).toString('base64');
const kit=new URL('../../ui-kit/',import.meta.url);
const txt=moduleURL(readFileSync(new URL('text.ts',kit),'utf8'));
const dom=moduleURL(readFileSync(new URL('dom.ts',kit),'utf8').replace('"./text"',JSON.stringify(txt)));
const lens = moduleURL(readFileSync(new URL('tool-lens.ts',kit),'utf8').replace('"./text"',JSON.stringify(txt)));
const {toolSummary,toolTraceHTML}=await import(moduleURL(readFileSync(new URL('steps.ts',kit),'utf8').replace('"./text"',JSON.stringify(txt)).replace('"./dom"',JSON.stringify(dom)).replace('"./tool-lens"',JSON.stringify(lens))));
const walk=node=>[node,...[...node.children].flatMap(walk)];
const find=(root,text)=>walk(root).find(n=>n.tag==='button' && n.textContent===text);
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const source=readFileSync(new URL('../../ui-kit/window/views/forge-panel.ts',import.meta.url),'utf8');
const code=stripTypeScriptTypes(source.replace(/^import .*;\r?\n/gm,'')).replace(/export /g,'');
const workSource=readFileSync(new URL('../../ui-kit/window/work-activity.ts',import.meta.url),'utf8');
const workCode=stripTypeScriptTypes(workSource.replace(/^import .*;\r?\n/gm,'')).replace(/export /g,'');
const factory=new Function('document','crypto','ApiError','channelURL','setTimeout','clearTimeout','cfg','ACTIONS = {}','toolSummary','toolTraceHTML',workCode+'\n'+code+';return {forgePanel};');
const sha='d'.repeat(64);
function task() {return {id:'code-fixture',goal:'Implement a parser → independent review → repair',status:'active',agents:[{id:'agent-fixture',role:'worker',model:'fixture-model',subtask:'Preserve authored edits while fixing parser.py',status:'unknown',request_status:'running',custody:'unknown',observation:{generation:'g-one',phase:'tool',tool:'coding_verify',observed_at:'2026-10-26T02:20:00Z'},result_ref:{kind:'result',sha256:sha}}]};}
function stand(options={}) {
  const root=new Element('section'),calls=[],timers=new Map(),delays=new Map();let seq=0;
  const state={tasks:[task()],recent:[],recentPage:[],nextCursor:null,scope:'one',eventPage:null,error:'',eventError:'',delay:null,payloadDelay:null,commandError:false,commandState:'queued',receiptDelay:null};
  const content='<script>inert output</script>\n'+'complete text 🐍\n'.repeat(900);
  const read=async(path,signal,body)=>{
    calls.push({path,signal,body});
    if(body) {if(state.commandError)throw Error('lost reply');return {command_id:body.command_id,state:state.commandState,result:state.commandResult,reason:state.commandReason};}
    if(path==='/api/forge/tasks?view=active'){if(state.delay)return await state.delay;if(state.error)throw Error(state.error);return {active:structuredClone(state.tasks),recent:structuredClone(state.recent),next_cursor:state.nextCursor};}
    const url=new URL(path,'http://fixture.invalid');
    if(url.pathname==='/api/phone/activity'){if(state.reviewError)throw Error(state.reviewError);return structuredClone(state.reviewPage || {recent_reviewers:[],recent_reviewers_cursor:null});}
    if(url.pathname==='/api/forge/tasks')return {active:structuredClone(state.tasks),recent:structuredClone(state.recentPage),next_cursor:null};
    if(url.pathname==='/api/forge/control') {
      if(url.searchParams.has('task_id'))return {commands:[]};
      if(state.receiptDelay)return await state.receiptDelay;
      return {command_id:url.searchParams.get('command_id'),state:state.commandState,result:{status:'unknown'}};
    }
    if(url.pathname==='/api/forge/events'){
      if(state.eventError)throw Error(state.eventError);
      if(state.eventPage)return state.eventPage;
      const offset=Number(url.searchParams.get('offset'));
      return {events:offset?[]:[{seq:1,kind:'model_result',tool:'coding_verify',at:'2026-10-26T02:20:00Z',output_ref:{sha256:sha}}],next_offset:100,has_more:false,generation:'g-one'};
    }
    if(url.pathname==='/api/forge/payload'){
      if(state.payloadDelay)return await state.payloadDelay;
      const points=Array.from(content),offset=Number(url.searchParams.get('offset')),end=Math.min(offset+8000,points.length);
      return {sha256:sha,text:points.slice(offset,end).join(''),offset,total_chars:points.length,next_offset:end<points.length?end:null};
    }
    throw Error(path);
  };
  const impl=factory(document,{getRandomValues:array=>webcrypto.getRandomValues(array)},Error,path=>path,(fn,delay)=>{const id=++seq;timers.set(id,fn);delays.set(id,delay);return id;},id=>{timers.delete(id);delays.delete(id)},{},{},toolSummary,toolTraceHTML);
  document.body.append(root);
  const panel=impl.forgePanel(root,read,10,{scope:()=>state.scope,...options});
  return {root,calls,state,panel,timers,delays,content};
}
async function open(test) {
  const team=walk(test.root).find(n=>n.className==='fold forge-task');team.open=true;await team.emit('toggle');
  const unit=walk(test.root).find(n=>n.className==='fold forge-unit');unit.open=true;await unit.emit('toggle');await tick();
  return {team,unit};
}
{
  const t=stand();t.panel.start();await tick();
  assert.match(t.root.textContent,/fixture-model/);assert.match(t.root.textContent,/состояние не подтверждено/);
  assert.match(t.root.textContent,/инструмент: coding_verify/);assert.match(t.root.textContent,/живость процесса неизвестна/);
  const {team,unit}=await open(t);
  await find(unit,'Ответ модели').click();await tick();
  const payload=walk(unit).find(n=>n.tag==='pre');
  assert.equal(payload.textContent,Array.from(t.content).slice(0,8000).join(''));
  await find(unit,'Следующие 8000 знаков').click();await tick();
  assert.equal(payload.textContent,t.content);
  assert.equal(find(unit,'Следующие 8000 знаков').hidden,true);
  assert.match(payload.textContent,/<script>/,'output is inert textContent, not HTML');
  await t.panel.refresh();await tick();
  assert.equal(walk(t.root).find(n=>n.className==='fold forge-task'),team);
  assert.equal(walk(t.root).find(n=>n.className==='fold forge-unit'),unit);
  assert.equal(team.open,true);assert.equal(unit.open,true);assert.equal(payload.textContent,t.content);
  assert.equal(t.timers.size,1,'manual refresh replaces rather than multiplies poll timers');
  t.state.error='disk unavailable';await t.panel.refresh();await tick();
  assert.match(t.root.textContent,/disk unavailable/);assert.match(t.root.textContent,/fixture-model/);
  t.panel.setReviewers({reviewers:[{id:'review/critic',name:'Критик',execution:'running',live:true}]});
  assert.match(t.root.textContent,/disk unavailable/,'review polling cannot erase an independent Forge transport error');
  t.state.error='';await t.panel.refresh();await tick();assert.doesNotMatch(t.root.textContent,/disk unavailable/);
  t.panel.stop();assert.equal(t.timers.size,0);
}
{
  const t=stand();let release;t.state.delay=new Promise(resolve=>release=resolve);
  t.panel.start();await tick();const before=t.root.textContent;
  t.panel.stop();assert.equal(t.calls[0].signal.aborted,true);
  release({active:[task()],recent:[],next_cursor:null});await tick();
  assert.equal(t.root.textContent,before,'late list cannot paint after leaving the tab');assert.equal(t.timers.size,0);
  t.state.delay=null;t.panel.start();await tick();assert.match(t.root.textContent,/fixture-model/);t.panel.stop();
}
{
  const t=stand();t.panel.start();await tick();const {unit}=await open(t);
  let release;t.state.payloadDelay=new Promise(resolve=>release=resolve);
  await find(unit,'Итог участника').click();await tick();t.panel.stop();
  release({sha256:sha,offset:0,text:'LATE_PRIVATE_OUTPUT',total_chars:19,next_offset:null});await tick();
  assert.doesNotMatch(t.root.textContent,/LATE_PRIVATE_OUTPUT/);assert.equal(t.timers.size,0);
}
{
  const t=stand();t.panel.start();await tick();const {unit}=await open(t);
  await find(unit,'Остановить участника').click();await tick();
  const sent=t.calls.filter(c=>c.body);assert.equal(sent.length,1);
  assert.equal(sent[0].body.agent_id,'agent-fixture');assert.equal(sent[0].body.expected_generation,'g-one');
  assert.match(unit.textContent,/в очереди; действие ещё не подтверждено/);
  await find(unit,'Остановить участника').click();await tick();assert.equal(t.calls.filter(c=>c.body).length,1);
  t.state.commandState='observed';await t.panel.refresh();await tick();
  assert.doesNotMatch(unit.textContent,/в очереди; действие ещё не подтверждено/,'observed receipt replaces queued feedback');
  assert.match(unit.textContent,/Получена расписка Forge:.*unknown/);
  t.state.tasks[0].agents[0].observation.generation='g-two';await t.panel.refresh();await tick();
  await find(unit,'Остановить участника').click();await tick();
  assert.equal(t.calls.filter(c=>c.body).at(-1).body.expected_generation,'g-two','control binds the latest observation, not a stale closure');
  t.panel.stop();
}
{
  const t=stand();t.panel.start();await tick();const {unit}=await open(t);
  t.state.commandError=true;await find(unit,'Остановить участника').click();await tick();
  assert.match(unit.textContent,/Результат передачи не подтверждён/);
  await find(unit,'Остановить участника').click();await tick();assert.equal(t.calls.filter(c=>c.body).length,1);
  t.panel.stop();
}
{
  const t=stand();t.state.eventError='journal invalid';t.panel.start();await tick();await open(t);
  assert.match(t.root.textContent,/История не прочиталась: journal invalid/);assert.doesNotMatch(t.root.textContent,/Записанных шагов пока нет/);t.panel.stop();
}
{
  const t=stand();t.panel.start();await tick();const {unit}=await open(t);
  await find(unit,'Остановить участника').click();await tick();
  const id=t.calls.filter(c=>c.body).at(-1).body.command_id;
  let release;t.state.receiptDelay=new Promise(resolve=>release=resolve);
  const refresh=t.panel.refresh();await tick();
  release({command_id:'wrong-id',state:'observed',result:{status:'stopped'}});await refresh;await tick();
  assert.match(unit.textContent,/в очереди; действие ещё не подтверждено/,'another command receipt cannot repaint feedback');
  t.state.receiptDelay=new Promise(resolve=>release=resolve);
  const observed=t.panel.refresh();await tick();
  release({command_id:id,state:'unknown',reason:'prior effect unresolved'});await observed;await tick();
  assert.doesNotMatch(unit.textContent,/в очереди; действие ещё не подтверждено/);
  assert.match(unit.textContent,/Результат управления неизвестен.*prior effect unresolved/);
  t.panel.stop();
}
// The real switch hook is intentionally a narrow, checked integration hunk.
{
  const t=stand({compact:true});t.state.tasks[0].status='done';
  t.state.tasks[0].agents.push({...t.state.tasks[0].agents[0],id:'grandchild',parent_unit_id:'agent-fixture',depth:1,status:'stop_pending'});
  const done=n=>({...task(),id:'done-'+n,goal:'done-'+n,status:'done',agents:[{...task().agents[0],status:'done'}]});
  t.state.recent=Array.from({length:20},(_,n)=>done(n));t.state.recentPage=Array.from({length:15},(_,n)=>done(n+20));t.state.nextCursor='exact-cursor';
  t.panel.start();await tick();
  assert.match(t.root.textContent,/остановка не подтверждена/);
  assert.equal(find(t.root,'Остановить участника'),undefined,'compact shared viewer is read-only, Plans retains controls');
  await find(t.root,'Ещё завершённые').click();await tick();
  assert.match(t.root.textContent,/done-34/);assert.match(t.root.textContent,/grandchild/);
  assert.match(t.calls.at(-1).path,/cursor=exact-cursor/);
  assert.equal(find(t.root,'Ещё завершённые').hidden,true);t.panel.stop();
}
{
  const t=stand();t.panel.start();await tick();const {unit}=await open(t);
  const selected=find(unit,'Итог участника');await t.panel.refresh();await tick();
  assert.equal(find(unit,'Итог участника'),selected,'stable reference retains focus identity across polls');
  let release;t.state.payloadDelay=new Promise(resolve=>release=resolve);
  await selected.click();await tick();
  t.state.scope='different-owner';t.state.tasks[0].agents[0].model='NEW_OWNER_MODEL';t.panel.start();await tick();
  release({sha256:sha,offset:0,text:'OLD_PRIVATE_PAYLOAD',total_chars:19,next_offset:null});await tick();
  assert.doesNotMatch(t.root.textContent,/OLD_PRIVATE_PAYLOAD|fixture-model/);assert.match(t.root.textContent,/NEW_OWNER_MODEL/);t.panel.stop();
}
{
  const t=stand();t.state.eventPage={generation:'g-one',events:[{seq:3,kind:'tool_result',tool:'SHOULD_NOT_PAINT'}],next_offset:99,has_more:false};
  t.panel.start();await tick();await open(t);assert.match(t.root.textContent,/Нарушена последовательность истории/);assert.doesNotMatch(t.root.textContent,/SHOULD_NOT_PAINT/);t.panel.stop();
}
const main=readFileSync(new URL('../../ui-kit/window/main.ts',import.meta.url),'utf8');
{
  const t=stand({compact:true});
  t.state.eventPage={generation:'g-one',events:[{seq:1,kind:'tool_start',call_id:'same',iteration:1,tool:'run',input_ref:{sha256:sha}}],next_offset:100,has_more:true};
  t.panel.start();await tick();const {unit}=await open(t);
  const action=walk(unit).find(n=>n.className.includes('forge-action st'));
  assert(action,'a real worker call is a folded action');assert.equal(action.open,false);
  assert.match(action.textContent,/неизвестен/);
  action.open=true;const args=action.querySelector('[data-trace-tab="args"]');
  t.state.eventPage={generation:'g-one',events:[
    {seq:2,kind:'tool_dispatch',call_id:'same',iteration:1,tool:'run',receipt:{handler:'forge_worker._dispatch',status:'entered'}},
    {seq:3,kind:'tool_result',call_id:'same',iteration:1,tool:'run',input_ref:{sha256:sha},output_ref:{sha256:sha}},
    {seq:4,kind:'tool_start',call_id:'same',iteration:2,tool:'inspect'},
    {seq:5,kind:'tool_result',call_id:'same',iteration:2,tool:'inspect',output_ref:{sha256:sha}},
    {seq:6,kind:'tool_start',call_id:'same',iteration:2,tool:'inspect'},
  ],next_offset:500,has_more:false};
  await find(unit,'Следующие шаги').click();await tick();
  const actions=walk(unit).filter(n=>n.className.includes('forge-action st'));
  assert.equal(actions.length,3,'repeated provider IDs and iterations remain distinct calls');
  assert.equal(actions[0],action);assert.equal(action.open,true,'receipts update the existing expanded action');
  assert.equal(action.querySelector('[data-trace-tab="args"]').getAttribute('aria-selected'),'true','receipt keeps the selected argument tab');
  assert.match(action.textContent,/исход неизвестен/);assert.match(action.textContent,/forge_worker\._dispatch/);
  assert(t.calls.some(c=>c.path.includes('after_seq=1')),'continuation uses the exact journal cursor');
  t.panel.stop();
}
{
  const t=stand({compact:true});
  t.state.tasks[0].agents=Array.from({length:20},(_,i)=>({...task().agents[0],id:'participant-'+i,subtask:'Narrow participant '+i}));
  t.panel.start();await tick();
  const units=walk(t.root).filter(n=>n.className.includes('forge-unit') && n.tag==='details');
  assert.equal(units.length,20,'compact roster never caps participant count');
  assert(units.every(n=>!n.open),'participant details start collapsed');
  units[19].open=true;await units[19].emit('toggle');await tick();
  assert(t.calls.some(c=>c.path.includes('unit_id=participant-19')),'last participant can load actions');
  await t.panel.refresh();await tick();
  assert.equal(units[19].open,true,'refresh preserves expanded participant');
  t.panel.stop();
}
assert.match(main,/if \(from === "plans" && id !== "plans"\) plans\.dispose\(\);/);
{
  const t=stand({compact:true});const unit=t.state.tasks[0].agents[0];
  unit.status='done';unit.started=Date.parse('2026-01-01T00:00:00Z')/1000;unit.finished='2026-01-01T00:01:30Z';
  t.panel.start();await tick();
  assert.match(t.root.textContent,/ждёт решения агента/,'terminal result is distinct from its acceptance');
  assert.equal(walk(t.root).find(n=>n.className==='forge-unit-time').textContent,'1 мин 30 с');
  unit.current_disposition='integrated';await t.panel.refresh();await tick();assert.match(t.root.textContent,/принят/);
  t.panel.stop();
}
assert.match(main,/if \(from === 'talk' && id !== 'talk'\) \{\s*talk\.leaveRoom\(\);\s*if \(app\.classList\.contains\("claude-layout"\)\) turnActivity\.pause\(\);\s*else panel\.dispose\(\);\s*\}/);
{
  const t=stand({compact:true,readOnly:true});t.state.tasks=[];t.panel.start();await tick();
  const active={id:'review-one/critic-one',name:'Ревью интеграции',execution:'running',live:true,started_at:Date.now()/1000-5};
  const done={id:'review-old/critic-old',name:'Критик',execution:'done',live:false,started_at:1,finished_at:71,summary:'Исправить parser.py'};
  t.panel.setReviewers({reviewers:[active],recent_reviewers:[done],recent_reviewers_cursor:'older'});
  assert.match(t.root.textContent,/1 участников/);assert.match(t.root.textContent,/Ревью интеграции/);assert.match(t.root.textContent,/Исправить parser.py/);
  const review=walk(t.root).find(n=>n.className==='work-reviewer');review.open=true;
  t.panel.setReviewers({reviewers:[{...active,summary:'Новый этап'}],recent_reviewers:[done],recent_reviewers_cursor:'older'});
  assert.equal(walk(t.root).find(n=>n.className==='work-reviewer'),review);assert.equal(review.open,true);
  t.state.reviewPage={recent_reviewers:[{...done,id:'review-earlier/critic',name:'Предыдущий критик',finished_at:61}],recent_reviewers_cursor:null};
  t.state.reviewError='review history unavailable';await find(t.root,'Ещё ревьюеры').click();await tick();
  t.panel.setReviewers({reviewers:[active],recent_reviewers:[done],recent_reviewers_cursor:'older'});
  await t.panel.refresh();await tick();assert.match(t.root.textContent,/review history unavailable/,'unrelated successful polls retain failed history feedback');
  t.state.reviewError='';
  await find(t.root,'Ещё ревьюеры').click();await tick();assert.match(t.root.textContent,/Предыдущий критик/);
  assert.doesNotMatch(t.root.textContent,/review history unavailable/,'successful retry clears only its own history error');
  t.panel.setReviewers({reviewers:[active],recent_reviewers:[done],recent_reviewers_cursor:'older'});
  assert.equal(find(t.root,'Ещё ревьюеры').hidden,true,'poll must not reset an exhausted history cursor');
  assert.match(t.root.textContent,/Предыдущий критик/,'loaded history remains across refresh');
  t.state.scope='another';t.panel.setReviewers({});assert.doesNotMatch(t.root.textContent,/Предыдущий критик|Исправить parser.py/);t.panel.stop();
}
{
  const t=stand({compact:true});t.panel.start();await tick();
  t.panel.setReviewers({reviewers:[{id:'review/agent-fixture',task_id:'code-fixture',unit_id:'agent-fixture',name:'Do not duplicate',execution:'running',live:true}]});
  assert.equal(walk(t.root).filter(n=>n.className==='work-reviewer').length,0,'same Forge task/unit appears once');
  assert.match(t.root.textContent,/1 участников/);t.panel.stop();
}
console.log('Forge production panel: pagination, inert content, stable expansion, failure preservation, abort/late-response fences, controls/generation/unknown delivery, one poll lifetime PASS');

{
  const t=stand();const ended=task();ended.agents[0].status='done';
  t.state.tasks=[];t.state.recent=[ended];t.panel.start();await tick();
  assert.deepEqual([...t.delays.values()],[10000],'only historical work uses slower discovery');
  const {unit}=await open(t);await find(unit,'Остановить участника').click();await tick();
  assert.deepEqual([...t.delays.values()],[10],'owner action immediately restores the active polling interval');
  t.panel.stop();
}

{
  const t=stand();t.panel.start();await tick();
  const before=t.calls.length;
  document.hidden=true;for(const fn of visibilityListeners)fn();
  await t.panel.refresh();await tick();
  assert.equal(t.calls.length,before,'hidden window must not reread Forge history');
  assert.equal(t.timers.size,0,'hidden view has no polling timer');
  document.hidden=false;for(const fn of visibilityListeners)fn();await tick();
  assert.ok(t.calls.length>before,'returning to the visible window refreshes immediately');
  t.panel.stop();assert.equal(visibilityListeners.size,0,'stopped panels release their visibility listener');
}

// Praxis drawer parity: team → participant, content stays beside its exact call.
{
  const t=stand({compact:true});t.state.eventPage={generation:'g-one',events:[
    {seq:1,kind:'model_start',iteration:1,model_requested:'requested-model',input_ref:{sha256:sha}},
    {seq:2,kind:'model_result',iteration:1,model:'observed-model',output_ref:{sha256:sha}},
    {seq:3,kind:'tool_start',iteration:1,call_id:'process-one',tool:'run',input_ref:{sha256:sha}},
    {seq:4,kind:'tool_dispatch',iteration:1,call_id:'process-one',tool:'run',receipt:{kind:'python',handler:'real.handler',status:'entered'}},
    {seq:5,kind:'tool_execution',iteration:1,call_id:'process-one',tool:'run',receipt:{kind:'process',argv:['python','<inert>.py'],cwd:'synthetic/path',pid:123,status:'returned',exit_code:0}},
    {seq:6,kind:'tool_result',iteration:1,call_id:'process-one',tool:'run',output_ref:{sha256:sha}},
    {seq:7,kind:'tool_execution',iteration:2,call_id:'other-call',tool:'inspect',receipt:{status:'unknown',error:'<script>not markup</script>'}},
  ],next_offset:700,has_more:false};
  t.panel.start();await tick();
  const team=walk(t.root).find(n=>n.className==='fold forge-task');assert.equal(team.open,false,'team nesting starts folded');
  assert.match(t.root.textContent,/worker · fixture-model/,'model identity is on the participant row');
  const {unit}=await open(t);
  const actions=walk(unit).filter(n=>n.className.includes('forge-action st'));
  assert.equal(actions.length,3,'model request/result and exact tool call receipts are grouped, orphan stays separate');
  assert.match(actions[0].textContent,/Запрошена модель: requested-model.*Ответила модель: observed-model/s);
  assert.match(actions[1].textContent,/real.handler/);assert.match(actions[1].textContent,/"exit_code": 0/);
  assert.match(actions[1].textContent,/"argv"/);assert.doesNotMatch(actions[1].textContent,/<script>/);
  assert.match(actions[2].textContent,/<script>not markup<\/script>/);
  await find(actions[0],'Ответ модели').click();await tick();
  const firstOutput=walk(actions[0]).find(n=>n.tag==='pre');
  assert.equal(firstOutput.textContent,Array.from(t.content).slice(0,8000).join(''));
  assert.equal(actions[1].querySelector('[data-trace-panel="response"] pre').textContent,'','reading a model response does not paint another call');
  await find(actions[1],'Прочитать JSON-ответ').click();await tick();
  assert.equal(firstOutput.textContent,Array.from(t.content).slice(0,8000).join(''),'each action retains its own read position');
  t.panel.stop();
}
{
  const t=stand({compact:true});t.panel.start();await tick();const {unit}=await open(t);
  let release;t.state.payloadDelay=new Promise(resolve=>release=resolve);
  await find(unit,'Ответ модели').click();await tick();t.panel.stop();
  release({sha256:sha,offset:0,text:'LATE_STOPPED_PAYLOAD',total_chars:20,next_offset:null});await tick();
  assert.doesNotMatch(t.root.textContent,/LATE_STOPPED_PAYLOAD/);
  t.state.payloadDelay=null;t.panel.start();await tick();
  await find(unit,'Следующие 8000 знаков').click();await tick();
  assert.match(t.root.textContent,/complete text/,'stopped read can resume at the same page rather than remaining busy forever');
  t.panel.stop();
}
{
  const t=stand();t.panel.start();await tick();const {unit}=await open(t);
  let release;t.state.payloadDelay=new Promise(resolve=>release=resolve);
  await find(unit,'Итог участника').click();await tick();
  t.state.tasks[0].agents[0].observation.generation='g-two';
  await t.panel.refresh();await tick();
  release({sha256:sha,offset:0,text:'OLD_GENERATION_RESULT',total_chars:21,next_offset:null});await tick();
  assert.doesNotMatch(t.root.textContent,/OLD_GENERATION_RESULT/,'generation switch invalidates result reads, not only event cursor');
  t.panel.stop();
}
console.log('Praxis-style Forge task nesting, observed model identity, complete inert receipts, call-local payloads and interrupted-read recovery PASS');

// Real forge_worker BrokenChannelError/TornStreamError receipt: partial output
// is not a model_result, but its retained payload must remain readable.
{
  const t=stand({compact:true});t.state.eventPage={generation:'g-one',events:[
    {seq:1,kind:'model_start',iteration:1,model_requested:'requested-model'},
    {seq:2,kind:'model_transport_error',error:'TornStreamError: <inert> stream interrupted',output_ref:{sha256:sha},attempt:0,retry:false,partial_not_dispatched:true},
    {seq:3,kind:'future_observation',input_ref:{sha256:sha},output_ref:{sha256:sha}},
  ],next_offset:300,has_more:false};
  t.panel.start();await tick();const {unit}=await open(t);
  const events=walk(unit).filter(n=>n.className==='forge-event st');assert.equal(events.length,2);
  const partial=events[0],future=events[1];
  assert.equal(partial.tag,'details');assert.match(partial.textContent,/Ошибка связи с моделью/);
  assert.match(partial.textContent,/TornStreamError: <inert> stream interrupted/);
  assert.match(partial.textContent,/Попытка 1 · без повтора/);
  assert.match(partial.textContent,/Частичный ответ сохранён; его действия не исполнялись/);
  assert.doesNotMatch(partial.textContent,/ответ записан|Ответила модель/,'transport error must not become model success');
  await find(partial,'Содержимое').click();await tick();
  const output=walk(partial).find(n=>n.tag==='pre');
  assert.equal(output.textContent,Array.from(t.content).slice(0,8000).join(''));
  assert.match(output.textContent,/<script>inert output<\/script>/,'payload stays inert text');
  await find(partial,'Следующие 8000 знаков').click();await tick();assert.equal(output.textContent,t.content);
  await find(future,'Аргументы').click();await tick();
  assert.equal(output.textContent,t.content,'future generic event keeps its own payload/cursor');
  assert(find(future,'Содержимое'),'generic events retain both reference kinds');
  t.panel.stop();
}
console.log('Generic producer transport errors retain inert, Unicode-paged, event-local partial outputs PASS');

{
  const t=stand({compact:true});t.state.tasks[0].agents[0].recovery={available:true,witness_recorded:false};
  t.state.commandState='observed';t.panel.start();await tick();const {unit}=await open(t);
  const details=unit.querySelector('.forge-recovery'),checkbox=details.querySelector('input');
  const prepare=find(details,'Сохранить свидетельство');
  assert.equal(find(unit,'Остановить участника'),undefined,'compact recovery does not duplicate ordinary actions');
  assert.equal(details.hidden,false);assert.equal(prepare.disabled,true);
  await prepare.click();await tick();assert.equal(t.calls.filter(c=>c.body).length,0);
  checkbox.checked=true;checkbox.dispatchEvent(new DOMEvent('change'));
  assert.equal(prepare.disabled,false);await prepare.click();await tick();
  const saved=t.calls.find(c=>c.body)?.body;
  assert.equal(saved.action,'prepare_recovery');assert.equal(saved.agent_id,'agent-fixture');
  assert.equal(saved.expected_generation,'g-one');assert.equal(saved.host_binding,'verified-local-execution-host');
  assert.ok(saved.reason); // Observed POST must immediately admit the next owner action.
  await find(details,'Проверить после перезагрузки').click();await tick();
  const verify=t.calls.filter(c=>c.body).at(-1).body;
  assert.equal(verify.action,'recover');assert.equal(verify.host_binding,undefined);
  const row=t.state.tasks[0].agents[0];row.custody='recovered_boundary';row.status='lost';
  row.recovery={available:false,witness_recorded:true};await t.panel.refresh();await tick();
  assert.equal(details.hidden,true);assert.match(unit.textContent,/право записи освобождено/);
  t.panel.stop();assert.equal(t.timers.size,0);
}
console.log('Legacy recovery needs explicit host confirmation and retains actual recovery state PASS');

{
  const t=stand({compact:true});const row=t.state.tasks[0].agents[0];
  row.recovery={available:true,witness_recorded:true,diagnostic:{code:'forge_history_corrupt',line:7,offset:831,journal_sha256:sha}};
  t.state.commandState='rejected';t.state.commandReason='Untranslated frame language';
  t.state.commandResult={diagnostic:{code:'forge_history_reboot_required'}};
  t.panel.start();await tick();const {unit}=await open(t);
  assert.match(unit.textContent,/строка 7, байтовое смещение 831/);assert.match(unit.textContent,new RegExp(sha));
  const details=unit.querySelector('.forge-recovery');
  assert.doesNotMatch(details.textContent,/Windows/,'recovery applies to the actual original host');
  await find(details,'Проверить после перезагрузки').click();await tick();
  assert.match(unit.textContent,/ещё не подтверждена новая загрузка того же хоста/);
  assert.doesNotMatch(unit.textContent,/Untranslated frame language/,'typed diagnostic uses independent UI captions');
  t.panel.stop();t.root.remove();
}
console.log('Corrupt shared journal diagnostics and typed recovery refusals remain visible in UI language PASS');

{
  const values=new Map();
  globalThis.localStorage={getItem:key=>values.get(key)??null,setItem:(key,value)=>values.set(key,value)};
  const first=stand({compact:true});first.panel.start();await tick();
  const active=first.root.querySelector('.forge-active');active.open=true;await active.emit('toggle');
  const {team,unit}=await open(first);await team.emit('toggle');
  unit.open=true;await unit.emit('toggle');
  first.panel.stop();first.root.remove();
  const reloaded=stand({compact:true});reloaded.panel.start();await tick();
  assert.equal(reloaded.root.querySelector('.forge-active').open,true);
  assert.equal(reloaded.root.querySelector('.forge-task').open,true);
  const retained=reloaded.root.querySelector('.forge-unit');assert.equal(retained.open,true);
  retained.open=false;await retained.emit('toggle');await reloaded.panel.refresh();await tick();
  assert.equal(retained.open,false,'polling does not reverse an explicit collapse');
  reloaded.state.tasks[0].agents[0].liveness={state:'unknown',error:'unreadable_liveness_record'};
  await reloaded.panel.refresh();await tick();assert.match(retained.textContent,/повреждена или недоступна/);
  reloaded.panel.stop();reloaded.root.remove();
  const again=stand({compact:true});again.panel.start();await tick();
  assert.equal(again.root.querySelector('.forge-unit').open,false,'collapse survives recreation after reload');
  again.panel.stop();again.root.remove();delete globalThis.localStorage;
}
console.log('Explicit Forge disclosures survive reload and corrupt observations stay visible PASS');

{
  // 3.1.1: a unit that only waits for an unproven Stop or for a recovery is unfinished, not at work.
  // Listed under active, such units kept the panel asking at the busy rate for as long as the window was open.
  const worker=(status,liveness,age=0)=>({...task().agents[0],status,liveness:liveness?{state:liveness,observed_at:new Date(Date.now()-age).toISOString()}:undefined});
  const cadence=async(unit)=>{const t=stand();const row=task();row.agents=[unit];t.state.tasks=[row];t.state.recent=[];t.panel.start();await tick();
    const delays=[...t.delays.values()];t.panel.stop();return delays;};
  assert.deepEqual(await cadence(worker('stop_pending','exited')),[10000],'an unproven Stop alone does not keep the busy rate');
  assert.deepEqual(await cadence(worker('unknown','exited')),[10000],'a dead worker waiting for a recovery does not either');
  assert.deepEqual(await cadence(worker('running','alive')),[10],'a running worker keeps the busy rate');
  assert.deepEqual(await cadence(worker('queued',undefined)),[10],'a worker waiting to start keeps it');
  assert.deepEqual(await cadence(worker('unknown','alive')),[10],'a worker seen alive just now keeps it');
  assert.deepEqual(await cadence(worker('unknown','alive',60000)),[10000],'a sighting a minute old does not');
  const fresh=stand();const row=task();row.agents=[];fresh.state.tasks=[row];fresh.state.recent=[];fresh.panel.start();await tick();
  assert.deepEqual([...fresh.delays.values()],[10],'a task without workers yet keeps the busy rate');fresh.panel.stop();
}
console.log('Forge panel cadence follows work in progress, not unfinished units PASS');

{
  const t=stand({compact:true,controls:true}), team=t.state.tasks[0], row=team.agents[0];
  team.team={pending:['report'],awaiting:['spec'],max_parallel:2,stops:[]};
  row.node_id='edit';row.mesh={id:'edit',parent:'lead',deps:['spec'],wait:{mode:'any',targets:['first','second']}};
  team.finish={state:'pending'};
  t.panel.start();await tick();const {unit}=await open(t);
  assert.match(t.root.textContent,/Ещё не запущены: report/);
  assert.match(t.root.textContent,/Ожидание решения: spec/);
  assert.match(t.root.textContent,/Завершение ещё не подтверждено/);
  assert.match(unit.textContent,/Получил задание от lead.*Ждёт первый ответ: first, second/);
  await find(unit,'Остановить ветку').click();await tick();
  assert.equal(t.calls.find(c=>c.body).body.agent_id,'agent-fixture','the control uses the actual attempt, not its logical node');
  row.mesh={...row.mesh,wait:null,stop_pending:true};
  team.finish={state:'merged',merge_sha:'a'.repeat(40)};
  await t.panel.refresh();await tick();
  assert.match(t.root.textContent,/Слияние: a{40}/);assert.match(unit.textContent,/Остановка ветки не подтверждена/);
  assert.doesNotMatch(unit.textContent,/Ждёт первый ответ/);assert.equal(unit.open,true);t.panel.stop();
}
