import { t as uiText } from "../../../lang/lang";
// Scheduled tasks and the board are distinct from subagent execution (Now).
import { esc, failHTML, md } from "../lib";
import { readForge } from "./forge-panel";
import { agendaWhen } from "../agenda-time";

const AGENDA_KIND: Record<string, string> = { get wake() { return uiText("ui.ui.kit.window.views.plans.601efa51bd"); }, get window() { return uiText("ui.ui.kit.window.views.plans.5943c4045e"); }, get message() { return uiText("ui.ui.kit.window.views.plans.682556de90"); }, get note() { return uiText("ui.ui.kit.window.views.plans.efc562bc9a"); }, get email() { return uiText("ui.ui.kit.window.views.plans.8f9e4e204d"); } };
import { cfg, ApiError } from '../api';
import { currentId } from '../agents';
import { S } from '../state';
import { stepsHTML, type RunDetail } from '../../steps';
import './plans.css';
interface Agenda {
  source?: string; complete?: boolean; snapshot_at?: string; active_count?: number|null; next_wake?: string|null;
  active: Array<{ id?: string; kind?: string; goal?: string|null; target?: string|null; when?: string|null; recur?: string|null; status?: string; when_at?: string|null; work_id?: string|null; after_run?: string|null; after_forge?: string[]|null; eligibility?: string }>;
  total: number|null;
}
const STATUS: Record<string, string> = { get active() { return uiText("ui.ui.kit.window.views.plans.cdd22f9fd0"); }, get running() { return uiText("ui.ui.kit.window.views.plans.bd280ebe5b"); }, get pending() { return uiText("ui.ui.kit.window.views.plans.1c0ab75146"); }, get scheduled() { return uiText("ui.ui.kit.window.views.plans.94096c9f49"); }, get completed() { return uiText("ui.ui.kit.window.views.plans.5f9b6607de"); }, get done() { return uiText("ui.ui.kit.window.views.plans.5f9b6607de"); }, get paused() { return uiText("ui.ui.kit.window.views.plans.0bb2232e2e"); }, get cancelled() { return uiText("ui.ui.kit.window.views.plans.8a09723017"); }, get failed() { return uiText("ui.ui.kit.window.views.plans.44d4090ae9"); }, get error() { return uiText("ui.ui.kit.window.views.plans.44d4090ae9"); }, get blocked() { return uiText("ui.ui.kit.window.views.plans.0d48eccfa9"); }, get waiting() { return uiText("ui.ui.kit.window.views.plans.1c0ab75146"); } };
type Alarm = Agenda['active'][number];
const size = 40;
function deadline(a: Alarm) {
  const names: Record<string,string> = {
    scheduled: uiText('work.scheduled'), due: uiText('work.due'), recurring: uiText('work.recurring'),
    claimed: uiText('work.claimed'), waiting_run: uiText('work.waiting_run'), waiting_forge: uiText('work.waiting_forge'),
    verify: uiText('work.verify'),
  };
  const key = a.eligibility || '';
  return Object.hasOwn(names, key) ? names[key] : Object.hasOwn(STATUS, a.status || '') ? STATUS[a.status!] : a.status;
}
function alarmRow(a: Alarm): string {
  const when = a.when_at || a.when;
  const kind = Object.hasOwn(AGENDA_KIND, a.kind || '') ? AGENDA_KIND[a.kind!] : a.kind;
  const meta = [kind, a.target, when && agendaWhen(when), a.recur].filter(Boolean).join(' · ');
  return `<article class="work-line"><div class="work-meta"><strong>${esc(deadline(a) || '')}</strong> ${esc(meta)}</div>
    <div class="work-goal">${esc(a.goal || a.id || '')}</div>${refs([a.id, a.work_id, a.after_run, ...(a.after_forge || [])])}</article>`;
}
function refs(ids: (string | undefined | null)[]) {
  const list = ids.filter(Boolean);
  return !list.length ? '' : `<details class="work-refs"><summary>${esc(uiText('work.ref'))}</summary><code>${list.map(i=>esc(i!)).join(' · ')}</code></details>`;
}
function more(left: number) {
  return `<button class="btn work-more" type="button">${esc(uiText('work.more', {count:String(Math.min(size,left)),left:String(left)}))}</button>`;
}
const warning = (text:string) => `<div role="status" class="work-warning">${esc(text)}</div>`;
function displaySchedule(p: Page, issue: string) {
  const data = p.last;
  const host = p.agenda;
  host.innerHTML = `<h3>${esc(uiText('work.schedule'))}</h3>` + (issue ? warning(issue) : '');
  if (!data) return;
  const search = document.createElement('input');
  search.type = 'search'; search.className = 'work-search'; search.placeholder = uiText('work.search');
  search.setAttribute('aria-label', search.placeholder); search.value = p.search;
  const header = document.createElement('div'); header.className = 'work-meta';
  const info = data.complete ? uiText('work.count',{active:String(data.active.length),total:String(data.total)}) : uiText('work.legacy');
  header.textContent = [info, uiText('work.old',{time:agendaWhen(p.observed)})].join(' · ');
  host.append(header);
  if (data.next_wake && !issue && data.complete) {
    const next = document.createElement('div'); next.textContent = uiText('work.next',{time:agendaWhen(data.next_wake)}); host.append(next);
  }
  const rows = document.createElement('div');
  if (data.active.length > 10 || p.search) host.append(search);
  host.append(rows);
  function draw() {
    const query = p.search.toLowerCase().trim();
    const matches = data!.active.filter(a=>!query || [a.goal,a.id,a.target,deadline(a),a.work_id,a.after_run,...(a.after_forge || [])].join(' ').toLowerCase().includes(query));
    rows.innerHTML = matches.slice(0,p.shown).map(alarmRow).join('') || (query ? esc(uiText('work.none')) : uiText('ui.ui.kit.window.views.plans.c12e165696'));
    if (matches.length > p.shown) {
      rows.insertAdjacentHTML('beforeend',more(matches.length-p.shown));
      rows.querySelector('button.work-more')!.addEventListener('click',()=>{
        const at = p.shown; p.shown += size; draw();
        const first = rows.children[at] as HTMLElement; first.tabIndex=-1;first.focus({preventScroll:true});
      });
    }
  }
  search.oninput=()=>{p.search=search.value;p.shown=size;draw();}; draw();
}

interface Page {
  shell: HTMLElement; agenda: HTMLElement; board: HTMLElement; work: HTMLElement; identity: string;
  refresh: HTMLButtonElement; last?: Agenda; observed: string; shown: number; search: string;
  rooms: Map<HTMLElement, string>;
}
const pages = new WeakMap<HTMLElement, Page>();
let active: {container:HTMLElement; page:Page; controller:AbortController} | undefined;
export function dispose() { active?.controller.abort(); active=undefined; }
function makePage(container:HTMLElement,identity:string) {
  const shell=document.createElement('div'); shell.className='center forge-plans';
  const agenda=document.createElement('section'), board=document.createElement('section'), work=document.createElement('div');
  const nav=document.createElement('div');nav.className='work-actions';
  const refresh=document.createElement('button');refresh.type='button';refresh.className='btn';
  const helpers=refresh.cloneNode() as HTMLButtonElement;helpers.textContent=uiText('work.helpers');
  helpers.onclick=()=>dispatchEvent(new CustomEvent('frame-go',{detail:{view:'now',openAgents:true}}));
  const wakes=refresh.cloneNode() as HTMLButtonElement;wakes.textContent=uiText('ui.ui.kit.window.main.9643f15ecb');
  wakes.onclick=()=>dispatchEvent(new CustomEvent('frame-go',{detail:'wakes'}));
  refresh.onclick=()=>{dispose();void render(container);};
  nav.append(helpers,wakes,refresh);
  const columns=document.createElement('div'),schedule=document.createElement('div'),cases=document.createElement('div');
  board.className='work-board'; cases.append(work,board);
  columns.className='work-columns';schedule.append(agenda);columns.append(cases,schedule);
  shell.append(nav,columns);container.replaceChildren(shell);
  const page:Page={shell,agenda,board,work,refresh,identity,rooms:new Map(),observed:'',shown:size,search:''};pages.set(container,page);return page;
}
const identity=()=>JSON.stringify([cfg.base,cfg.agent,currentId(),cfg.key]);
export async function render(container:HTMLElement):Promise<void> {
  const key=identity();
  if(active?.container===container && active.page.identity===key && active.page.shell.parentNode===container) return;
  dispose();
  const old=pages.get(container);
  const p=old?.identity===key && old.shell.parentNode===container ? old : makePage(container,key);
  const current={container,page:p,controller:new AbortController()}; active=current;
  const signal=current.controller.signal;
  const live=()=>active===current && p.shell.isConnected && key===identity();
  p.refresh.disabled=true;p.refresh.textContent=uiText('work.refreshing');
  p.rooms.clear(); p.work.replaceChildren(); p.board.replaceChildren(); p.agenda.replaceChildren();
  // BOARD.md is an authored snapshot, possibly older than the live cards.
  const board=document.createElement('details'),label=document.createElement('summary'),contents=document.createElement('div');
  board.className='work-refs';label.textContent=uiText('work.board');board.append(label,contents);p.board.append(board);
  board.ontoggle=async()=>{
    if(!live() || !board.open || contents.childNodes.length)return;
    contents.textContent=uiText('work.refreshing');
    try {
      const data=await readForge<{board?:string}>('/api/board',signal);
      if(live())contents.innerHTML=`<div class="card md">${md(data.board || uiText('ui.ui.kit.window.views.plans.9df3b9ee07'))}</div>`;
    } catch(e){if(live())contents.innerHTML=failHTML(e,{retry:false});}
  };
  await Promise.all([
    readForge<Agenda>('/api/agenda',signal).then(a=>{
      if(!live())return;
      const legacy=a?.source===undefined;
      if(!Array.isArray(a?.active) || !Number.isSafeInteger(a.total) || a.total! < a.active.length ||
        (!legacy && (a.source!=='ok' || !a.complete || a.active_count!==a.active.length))) {
        displaySchedule(p,a?.source==='missing'?uiText('work.missing'):uiText('work.error'));return;
      }
      p.last=a;p.observed=a.snapshot_at || new Date().toISOString();displaySchedule(p,'');
    },e=>{
      if(!live())return;
      if(e instanceof ApiError && [401,403].includes(e.status ?? 0)){p.last=undefined;p.search='';}
      displaySchedule(p,uiText('work.error'));
    }),
    showWork(p,signal,live),
  ]);
  if(live()){p.refresh.disabled=false;p.refresh.textContent=uiText('work.refresh');}
}

type Group = 'cards'|'runs'|'files';
interface Entry {
  id:string; goal?:string; next_move?:string; blocker?:string; status:string; attention?:boolean;
  workers?:number; reserved_receipts?:number; revision?:number; hold?:string;
  kind?:string; time_rule?:string; when_at?:string; received?:boolean; notice?:boolean;
  waiting_for?:string[]; source_run?:string; chat_id?:string; report?:string; source?:string;
  updated_at?:string; run_id?:string; target_chat_id?:string; truncated?:boolean; partial?:boolean; redacted?:boolean;
}
interface Slice {
  issues?:Record<string,number>;
  items:Entry[];total:number;offset:number;next_offset:number|null;revision:string;incomplete:boolean;stale:boolean;
}
type Snapshot = Record<Group,Slice>;

function caseWait(a: Entry): string {
  if (a.hold === 'cancelled') return uiText('work.hold.cancelled');
  if (a.hold === 'uncertain') return uiText('work.hold.uncertain');
  if (a.status === 'blocked') return uiText('work.case.blocked');
  const mode = a.waiting_for?.[0];
  if ((mode === 'forge' || mode === 'all') && a.workers) {
    return uiText('work.case.workers', {received:String(a.reserved_receipts ?? 0), total:String(a.workers)});
  }
  const time = a.when_at && agendaWhen(a.when_at);
  if (mode === 'manual') return uiText('work.case.paused');
  if (mode === 'time' && time) return uiText('work.case.at', {time});
  if (mode === 'message' || mode === 'document') {
    const doc = mode === 'document';
    if (a.received) {
      const received = doc ? uiText('work.case.document_in') : uiText('work.case.message_in');
      return time && a.time_rule === 'both' ? received + ' · ' + uiText('work.case.after', {time}) : received;
    }
    if (time && a.time_rule === 'either') return doc ? uiText('work.case.document_either', {time}) : uiText('work.case.message_either', {time});
    if (time && a.time_rule === 'both') return doc ? uiText('work.case.document_both', {time}) : uiText('work.case.message_both', {time});
    return doc ? uiText('work.case.document') : uiText('work.case.message');
  }
  if (a.status === 'ready') return uiText('work.ready');
  if (a.status === 'running') return uiText('work.progress');
  return '';
}

function caseReport(a: Entry): string {
  if (a.notice) return (a.report === 'ready' ? uiText('work.case.notice') : uiText('work.case.notice_unknown')) + ' · ' + uiText('work.case.reply');
  switch (a.report) {
    case 'owed': return uiText('work.case.reply');
    case 'ready': return uiText('work.case.ready');
    case 'queued': return uiText('work.case.queued');
    case 'unknown': return uiText('work.case.unknown');
    case 'refused': return uiText('work.report_refused');
    case '': return uiText('work.case.no_reply');
    default: return uiText('work.verify');
  }
}

// Keep the link current if the catalog finishes after the cards, a chat is
// renamed, or another window archives it. Never synthesize a missing room.
let catalogIdentity = '';
export function roomsChanged() {
  catalogIdentity = identity();
  refreshRoomLinks();
}
function refreshRoomLinks() {
  if (!active || active.page.identity !== identity()) return;
  const {page, controller} = active;
  for (const [slot, key] of page.rooms) {
    if (!slot.isConnected) { page.rooms.delete(slot); continue; }
    const find = () => catalogIdentity === page.identity && S.rooms.find(r => r.key === key && !r.stub && r.kind === 'window');
    const room = find();
    if (!room) { slot.textContent = uiText('work.case.missing_chat'); continue; }
    const label = uiText('work.case.chat', {name:room.name});
    if (slot.firstElementChild?.textContent === label) continue;
    const button = document.createElement('button');
    button.type = 'button'; button.className = 'btn'; button.textContent = label;
    button.onclick = () => {
      if (controller.signal.aborted || !slot.isConnected || page.identity !== identity()) return;
      const current = find();
      if (current) dispatchEvent(new CustomEvent('frame-open-room', {detail:current}));
      else refreshRoomLinks();
    };
    slot.replaceChildren(button);
  }
}

function archiveCheck(row:HTMLElement, a:Entry, signal:AbortSignal, live:()=>boolean) {
  const button = document.createElement('button'), output = document.createElement('div');
  button.type = 'button'; button.className = 'btn'; button.textContent = uiText('work.case.check');
  output.className = 'work-warning'; output.setAttribute('role','status');
  output.textContent = uiText('work.case.uncertain');
  row.append(output, button);
  const reload = () => {
    const parent = active?.page.shell.parentElement;
    if (parent) { pages.delete(parent); dispose(); void render(parent); }
  };
  button.onclick = async () => {
    if (!live() || !row.isConnected || button.disabled) return;
    button.disabled = true;
    output.className = 'work-warning';
    output.textContent = uiText('work.refreshing');
    const query = new URLSearchParams({section:'cards',check:a.id,revision:String(a.revision),evidence:'1'});
    try {
      const result = await readForge<{archive:string;timestamp?:string;reason?:string}>('/api/work-status?'+query,signal);
      if (live() && row.isConnected) {
        if (result.reason === 'profile' || result.reason === 'changed') {
          // This row may no longer belong to the open profile. Do not leave
          // its goal or the previous snapshot's navigation on screen.
          reload();
          return;
        }
        output.textContent = result.archive === 'match' ? uiText('work.case.match') :
          result.archive === 'absent' ? uiText('work.case.absent') :
          result.archive === 'conflict' ? uiText('work.case.conflict') : uiText('work.case.unavailable');
        if (result.archive === 'match') {
          output.className = 'work-evidence';
          if (result.timestamp && Number.isFinite(Date.parse(result.timestamp))) {
            const time = document.createElement('strong');
            time.textContent = uiText('work.receipt.time',{time:agendaWhen(result.timestamp)});
            output.prepend(time);
          }
        }
      }
    } catch (e) {
      if (live() && e instanceof ApiError && [401,403].includes(e.status ?? 0)) {
        reload();
        return;
      }
      if (live() && row.isConnected) output.textContent = uiText('work.case.unavailable');
    } finally { button.disabled = false; }
  };
}

function caseRow(p:Page, group:Group, a:Entry, signal:AbortSignal, live:()=>boolean) {
  const row = document.createElement('article'); row.className = 'work-line work-case';
  if (a.redacted) { row.textContent = uiText('work.private'); return row; }
  const archive = group === 'cards' && a.report === 'unknown' && Number.isSafeInteger(a.revision) && a.revision! > 0;
  const check = !archive && (group === 'runs' || ['unknown','refused'].includes(a.report || ''));
  const waiting = group === 'runs' ? uiText('work.check_run') : caseWait(a);
  const showStep = a.next_move && (a.status !== 'verifying' || a.notice);
  row.innerHTML = `${a.goal ? `<div class="work-goal">${esc(a.goal)}</div>` : ''}
    ${waiting ? `<div class="case-wait">${esc(waiting)}</div>` : ''}
    ${showStep ? `<div class="case-step">${esc(uiText('work.step', {step:a.next_move!}))}</div>` : ''}
    ${a.truncated ? `<div class="work-meta">${esc(uiText('work.case.partial'))}</div>` : ''}
    ${group === 'runs' ? '' : `<div class="case-report">${esc(caseReport(a))}</div>`}
    ${check ? `<div class="work-warning">${esc(uiText('work.advice'))}</div>` : ''}`;
  if (archive) archiveCheck(row,a,signal,live);
  const slot = document.createElement('div'); slot.className = 'case-room';
  row.append(slot); p.rooms.set(slot, a.chat_id || '');
  return row;
}

function workRow(p:Page, group:Group, a:Entry, signal:AbortSignal, live:()=>boolean) {
  if (a.kind === 'case') return caseRow(p,group,a,signal,live);
  const row=document.createElement('article');row.className='work-line';
  const run=group==='runs'?a.id:a.source_run || a.run_id;
  const archive = group==='cards' && a.kind==='linked' && a.report==='unknown' && !a.redacted && Number.isSafeInteger(a.revision) && a.revision! > 0;
  const needsCheck=group==='runs' || a.report==='unknown' || ['uncertain','unknown','in_doubt','unconfirmed','sending','expired'].includes(a.status);
  const fileStatus=a.status==='waiting_text'?uiText('work.waiting_text'):a.status==='authority'?uiText('work.authority'):a.status==='channel_unavailable'?uiText('work.channel'):a.status==='failed'?uiText('work.refused'):uiText('work.pending');
  const status=needsCheck?uiText('work.verify'):group==='files'?fileStatus:
    a.status==='ready'?uiText('work.ready'):['blocked','deferred'].includes(a.status)?uiText('work.blocked'):a.status==='verifying'?uiText('work.review'):
    a.waiting_for?.length || a.status==='waiting'?uiText('work.waiting'):
    Object.hasOwn(STATUS,a.status)?STATUS[a.status]:uiText('work.progress');
  const reports:Record<string,string>={owed:uiText('work.owed'),ready:uiText('work.report_ready'),queued:uiText('work.report_ready'),unknown:uiText('work.report_unknown'),accepted:uiText('work.accepted'),refused:uiText('work.report_refused'),withdrawn:uiText('work.withdrawn')};
  const goal=a.redacted?uiText('work.private'):group==='runs'?uiText('work.check_run'):group==='files' && a.target_chat_id ?
    uiText('work.file',{address:String(a.target_chat_id)}):a.goal || a.id;
  const stamp=a.updated_at && agendaWhen(a.updated_at);
  row.innerHTML=`<div class="work-meta">${group==='runs'?'':`<strong class="${needsCheck || a.attention?'work-alert':''}">${esc(status)}</strong>`} ${esc(stamp || '')}</div>
    <div class="work-goal">${esc(goal)}${a.truncated?'…':''}</div>
    ${a.report && Object.hasOwn(reports,a.report)?`<div>${esc(archive && a.notice ? uiText('work.case.notice_unknown') : reports[a.report])}</div>`:''}
    ${a.blocker?`<div>${esc(a.blocker)}</div>`:''}
    ${a.next_move?`<div>${esc(uiText('work.step',{step:a.next_move}))}</div>`:''}
    ${needsCheck && !archive?`<div>${esc(uiText('work.advice'))}</div>`:''}
    ${refs([...new Set([a.id,a.status,a.source,a.report,run,...(a.waiting_for || [])])])}`;
  if (archive) {
    archiveCheck(row,a,signal,live);
    const slot = document.createElement('div'); slot.className='case-room';
    row.append(slot); p.rooms.set(slot, a.chat_id || '');
  }
  const room=!a.redacted && S.rooms.find(r=>r.key===a.chat_id);
  if(room && !archive){
    const link=document.createElement('button');link.className='btn';link.type='button';link.textContent=uiText('work.room');
    link.onclick=()=>live() && dispatchEvent(new CustomEvent('frame-open-room',{detail:room}));row.append(link);
  }
  if(run && !a.redacted){
    const details=document.createElement('details'), title=document.createElement('summary'), steps=document.createElement('div');
    details.className='work-refs';title.textContent=uiText('work.steps');details.append(title,steps);row.append(details);
    let loading = false;
    details.ontoggle=async()=>{
      if(!live() || !details.open || loading)return;
      loading = true;
      steps.textContent=uiText('work.refreshing');
      try {
        const d=await readForge<RunDetail>('/api/run/'+encodeURIComponent(run),signal);
        if(live() && details.isConnected && d.id===run)steps.innerHTML=stepsHTML(d);
      } catch(e){if(live() && details.isConnected)steps.innerHTML=failHTML(e,{retry:false});} finally { loading=false; }
    };
  }
  return row;
}
async function showWork(p:Page,signal:AbortSignal,live:()=>boolean) {
  const host = p.work;
  const sections:Record<Group,string>={cards:uiText('work.open'),runs:uiText('work.verify'),files:uiText('work.files')};
  const url='/api/work-status?limit='+size;
  await Promise.all((['cards','runs','files'] as const).map(async group=>{
    const section=document.createElement('section'); host.append(section);
    section.dataset.work=group;
    section.textContent=sections[group]+' · '+uiText('work.refreshing');
    try {
      const part=(await readForge<Snapshot>(url+'&section='+group,signal))[group];
      if(!live())return;
      if(!Array.isArray(part?.items))throw Error();
      if(!part.items.length && !part.incomplete && group!=='cards'){section.remove();return;}
      function draw(slice:Slice) {
        if(slice.offset===0){
          const count = slice.incomplete ? (slice.total > 0 ? '≥ ' + slice.total : '…') : String(slice.total);
          section.innerHTML=`<h3>${esc(sections[group])} <span>${esc(count)}</span></h3>`;
          if(slice.stale)section.insertAdjacentHTML('beforeend',warning(uiText('work.changed')));
          if(!slice.items.length && !slice.incomplete)section.insertAdjacentHTML('beforeend',`<div class="work-meta">${esc(uiText('work.empty'))}</div>`);
        }
        if(slice.incomplete && !section.querySelector('.work-incomplete')) {
          const profile = group === 'cards' && slice.issues?.profile;
          const unavailable = group === 'cards' && slice.issues?.profile_unavailable;
          const text = unavailable ? uiText('work.profile.unavailable') : profile ? uiText('work.case.profile') : uiText('work.unknown');
          section.insertAdjacentHTML('beforeend',`<div class="work-incomplete">${warning(text)}</div>`);
          if (profile || unavailable) {
            const guide = document.createElement('details'); guide.className='work-refs';
            const title = document.createElement('summary'); title.textContent=uiText('work.profile.help'); guide.append(title);
            const steps = document.createElement('ol');
            for (const detail of [uiText('work.profile.stop'),uiText('work.profile.restore'),uiText('work.profile.review')]) {
              const li = document.createElement('li'); li.textContent=detail; steps.append(li);
            }
            guide.append(steps); section.querySelector('.work-incomplete')!.append(guide);
          }
        }
        section.append(...slice.items.map(a=>workRow(p,group,a,signal,live)));
        refreshRoomLinks();
        if(slice.next_offset===null)return;
        section.insertAdjacentHTML('beforeend',more(slice.total-slice.next_offset));
        const button=section.querySelector<HTMLButtonElement>('.work-more')!;
        button.onclick=async()=>{
          if(!live())return;
          button.disabled=true;
          try {
            const query=new URLSearchParams({section:group,[group+'_offset']:String(slice.next_offset),[group+'_revision']:slice.revision});
            const page=(await readForge<Snapshot>(url+'&'+query,signal))[group];
            if(!live())return;
            if(!page.stale && (page.offset!==slice.next_offset || page.revision!==slice.revision))throw Error();
            button.remove();draw(page);
          } catch(e) {
            if(!live())return;
            if(e instanceof ApiError && [401,403].includes(e.status ?? 0)) {
              p.last=undefined; p.search=''; dispose(); void render(p.shell.parentElement!); return;
            }
            button.disabled=false;button.textContent=uiText('work.status_error')+' · '+uiText('work.refresh');
          }
        };
      }
      draw(part);
    } catch {if(live())section.innerHTML=warning(sections[group]+' · '+uiText('work.status_error'));}
  }));
}
