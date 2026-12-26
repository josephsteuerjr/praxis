// Two observers execute the Settings poller and source-mode reader against
// the same synthetic profile, with no commands dispatched to a real host.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import './fixtures/ru-localization.mjs';
const {setLocale, t} = await import('../../lang/lang.ts');
const read = path => readFileSync(new URL('../../ui-kit/window/'+path, import.meta.url), 'utf8');
const controls = stripTypeScriptTypes(read('update-operation-controls.ts')).replace(/^import .*;\r?\n/gm,'').replace(/export /g,'');
const frame = read('views/settings-frame.ts');
const part = (start, end) => {
  const i = frame.indexOf(start), j = frame.indexOf(end, i);
  assert.ok(i >= 0 && j > i);
  return stripTypeScriptTypes(frame.slice(i, j));
};
const observer = new Function('shell', `
  ${controls}
  const pythonUpdate=true, settingsScope='selected-agent', activityScope=()=>settingsScope;
  const updOut={isConnected:true}, feedOut={}, cancelUpdate={}, resumeUpdate={}, resetUpdate={}, refreshUpdate={},
    dlBtn={}, checkUpdate={}, restoreUpstream={}, confirmAgentUpdate={}, sourceChoices={isConnected:true};
  const modeChoice={configure(modes,mode,locked){Object.assign(this,{modes,mode,locked})}};
  const showMode=()=>{}, showDetail=()=>{}, renderSettingsWork=()=>{}, sourceHint={};
  let sourceMode,agentProposalId,progressUpdate,timer;
  const setTimeout=fn=>timer=fn, clearTimeout=()=>timer=undefined;
  ${part('  let modeRead =', '  about.addEventListener(')}
  ${part('  let observedUpdateId =', '  const updateWork=')}
  return {admit(id){beginUpdateObservation(); observedUpdateId=id}, poll:restoreUpdateProgress,
    tick(){const fn=timer;timer=undefined;return fn()}, get scheduled(){return !!timer},
    modes:loadSourceModes, modeChoice, confirmAgentUpdate, checkUpdate, updOut,
    get visible(){return visibleUpdate}, cancelUpdate};
`);
let row, modes;
const host=async cmd=>{
  if(cmd==='update_progress')return row;
  assert.equal(cmd,'update_agent_request');
  return {source_modes:modes,proposal_current:!!row,id:row?.id,state:row?.job_state,source_mode:row?.mode};
};
for(const language of ['ru','en','fr','zh']) {
  setLocale(language);
  const a=observer(host), b=observer(host);
  modes=['clean','preserve'];
  row={id:'first',stage:'downloading',job_state:'running',mode:'clean',can_cancel:true};
  a.admit(row.id); await a.poll(); await b.poll();
  assert.ok(a.checkUpdate.disabled && b.checkUpdate.disabled);
  row={...row,id:'second',mode:'preserve'};
  b.admit(row.id); await b.poll(); await a.tick();
  assert.equal(a.visible.id,'second');
  assert.equal(a.modeChoice.mode,'preserve');
  assert.equal(a.cancelUpdate.hidden,false);
  row=null;
  await b.tick(); await a.tick();
  for(const view of [a,b]) {
    assert.equal(view.visible,null);assert.equal(view.updOut.textContent,'');
    assert.equal(view.scheduled,false);assert.equal(view.checkUpdate.disabled,false);
    assert.equal(view.cancelUpdate.hidden,true);assert.equal(view.modeChoice.mode,undefined);
  }
  row={id:'offer',stage:'requested',job_state:'awaiting',mode:'preserve'};
  await a.modes();await a.poll();
  assert.equal(a.modeChoice.locked,true); assert.equal(a.checkUpdate.disabled,false);
  assert.equal(a.confirmAgentUpdate.hidden,false);
  assert.equal(a.updOut.textContent,t('update.proposal.awaiting'));
  modes=['clean'];await b.modes();await b.poll();
  assert.equal(b.confirmAgentUpdate.hidden,true);assert.equal(b.modeChoice.locked,false);
  row={...row,job_state:'declined'}; // older host retained phase=requested
  for(const view of [a,b]) {
    await view.tick();
    assert.equal(view.updOut.textContent,t('update.proposal.declined'));
    assert.equal(view.scheduled,false);assert.equal(view.checkUpdate.disabled,false);
    assert.equal(view.modeChoice.locked,false);assert.equal(view.confirmAgentUpdate.hidden,true);
  }
}
console.log('Settings observes replacement, dismissal, unavailable proposal and decline across windows PASS');
