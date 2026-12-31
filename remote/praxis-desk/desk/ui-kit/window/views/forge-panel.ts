// Owner Forge viewer. Persisted observations are not process-liveness probes.
import { ApiError, channelURL, cfg } from "../api";
import { ACTIONS, toolTraceHTML, toolSummary, type ToolDetail, type ExecutionReceipt } from "../../steps";
import {workActivity,type WorkActivity,type Reviewer} from '../work-activity';

export interface ForgeRef { kind: "payload" | "result" | "request"; sha256: string; size_bytes?: number }
export interface ForgeUnit {
  id: string; parent_unit_id?: string; depth?: number; ancestry_unknown?: boolean;
  role?: string; model?: string; subtask?: string; status?: string; request_status?: string;
  finish_reason?: string;
  continuation_available?: boolean;
  custody?: string; current_disposition?: string; stale_dispositions?: number;
  recovery?: {proven?: boolean; witness_present?: boolean};
  history_diagnostic?: {code?: string; line?: number; offset?: number; journal_sha256?: string; record_sha256?: string};
  started?: number; created?: string; finished?: string;
  observation?: { generation?: string; phase?: string; tool?: string; observed_at?: string; iteration?: number };
  result_ref?: ForgeRef; request_ref?: ForgeRef; payload_refs?: Record<string, ForgeRef>;
  liveness?: {state: string; observed_at?: string; basis?: string}; process_liveness?: string;
}
interface ActivityCounts { running: number; waiting: number; unresolved: number }
export interface ForgeTask { id: string; kind?: string; goal?: string; status?: string; agents: ForgeUnit[]; max_active_workers?: number; control?: {action?: string}; recovery_units?: {id:string; kind:string; status:string; history_diagnostic?:ForgeUnit['history_diagnostic']}[]; activity_counts?: ActivityCounts }
interface EventRow { seq: number; kind: string; at?: string; tool?: string; generation?: string; iteration?: number; call_id?: string; input_ref?: ForgeRef; output_ref?: ForgeRef; receipt?: ExecutionReceipt; executions?: ExecutionReceipt[]; outcome?: string; target?: string; error?: string; reason?: string; retry?: boolean }
interface EventPage { events: EventRow[]; next_offset: number; next_after_seq: number; has_more: boolean; pending_tail?: boolean; generation: string }
interface PayloadPage { sha256: string; text: string; offset: number; total_chars: number; next_offset: number | null }
interface ActivityPage { active: ForgeTask[]; recent: ForgeTask[]; next_cursor: string | null }
interface PanelOptions { collapsed?: boolean; single?: boolean; compact?: boolean; readOnly?: boolean; recovery?: boolean; scope?: () => string; onPlans?: () => void }
interface Command { command_id: string; state: string; task_id?: string; agent_id?: string; action?: string; host_binding?: string; reason?: string; result?: unknown }
type Read = <T>(path: string, signal: AbortSignal, body?: unknown) => Promise<T>;

const STATUS: Record<string, string> = { stalled: "работа не завершена", timed_out: "истекло время", active: "в работе", running: "выполняется", queued: "в очереди", pending: "в очереди", done: "завершено", completed: "завершено", paused: "на паузе", waiting: "ожидает", stop_pending: "остановка не подтверждена", lost: "связь потеряна", cancelled: "отменено", stopped: "остановлено", failed: "ошибка", error: "ошибка", unknown: "состояние не подтверждено", abandoned: "оставлено", awaiting_acceptance: "ждёт приёмки" };
const FINISH: Record<string, string> = { iteration_limit: "исчерпан лимит шагов", max_tokens: "достигнут лимит ответа", timeout: "истекло время", incomplete: "работа не завершена", provider_route_changed: "сменился маршрут модели",
  empty_response: "пустой ответ модели", torn_response: "ответ модели оборвался",
  provider_refused: "провайдер временно отказал", provider_blocked: "провайдер недоступен" };
const TERMINAL = new Set(['done', 'completed', 'cancelled', 'canceled', 'stopped', 'failed', 'error', 'stalled', 'timed_out', 'passed', 'passed_with_skips', 'stale', 'lost', 'abandoned', 'closed']);
const WAITING = new Set(['queued', 'pending', 'paused', 'waiting']);
const PHASE: Record<string, string> = { starting: "начало", model: "ожидание модели", tool: "инструмент", waiting: "ожидание", finishing: "сохранение результата", finished: "результат сохранён", ready: "граница продолжения", stopped: "остановка по записи", error: "ошибка по записи", checkpoint: "контрольная точка", queued: "очередь" };
const ACCEPTED: Record<string, string> = { integrated: "принят", irrelevant: "не нужен", deferred: "отложен" };
const label = (v = "") => STATUS[v] || v || "нет записи";
const el = (tag: string, cls = "", text = ""): HTMLElement => {
  const node = document.createElement(tag); node.className = cls; node.textContent = text; return node;
};
const button = (title: string, action: () => void) => {
  const node = document.createElement("button"); node.type = "button"; node.className = "btn"; node.textContent = title;
  node.addEventListener("click", action); return node;
};
const query = (path: string, data: Record<string, string | number>) => path + "?" + new URLSearchParams(Object.entries(data).map(([k,v]) => [k, String(v)]));
const errorText = (e: unknown) => e instanceof Error ? e.message : String(e);
const shortGoal = (text: string, limit = 130) => { const chars = Array.from(text.split('\n')[0]); return chars.slice(0, limit).join('') + (chars.length > limit ? '…' : ''); };
function hasLiveProcess(unit: ForgeUnit): boolean {
  const age = Date.now() - Date.parse(unit.liveness?.observed_at || '');
  return unit.liveness?.state === 'alive' && age >= -5000 && age < 15000;
}
function activityFor(task: ForgeTask): ActivityCounts {
  if (task.activity_counts) return task.activity_counts;
  // During a frontend/backend rollout an older server may only have unit records.
  const counts = {running: 0, waiting: 0, unresolved: task.recovery_units?.length || 0};
  for (const unit of task.agents) {
    const status = unit.status || 'unknown';
    if (unit.custody === 'recovered' || TERMINAL.has(status)) continue;
    if (status === 'running' && hasLiveProcess(unit)) counts.running++;
    else if (WAITING.has(status)) counts.waiting++;
    else counts.unresolved++;
  }
  return counts;
}
function unitDuration(unit: ForgeUnit): string {
  if (!unit.started || !Number.isFinite(unit.started)) return '';
  const observed=Date.parse(unit.liveness?.observed_at || unit.observation?.observed_at || '');
  const end=unit.finished ? Date.parse(unit.finished) : hasLiveProcess(unit) ? Date.now() : observed;
  if (!Number.isFinite(end)) return '';
  const seconds=Math.max(0,Math.floor(end/1000-unit.started));
  return seconds<60 ? `${seconds} с` : `${Math.floor(seconds/60)} мин ${seconds%60} с`;
}

// HTTP deliberately: AbortController owns each mounted read (the shared tunnel
// has no cancellation API). Same authenticated URL and route authorization.
export const readForge: Read = async <T>(path: string, signal: AbortSignal, body?: unknown): Promise<T> => {
  const response = await fetch(channelURL(path), { signal, cache: "no-store", method: body === undefined ? "GET" : "POST",
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body) });
  if (!response.ok) throw new ApiError(await response.text(), response.status);
  return response.json();
};

interface UnitView {
  details: HTMLDetailsElement; title: HTMLElement; meta: HTMLElement; brief: HTMLElement; goalSummary: HTMLElement; stateSummary: HTMLElement; elapsed: HTMLElement;
  controls: HTMLElement; refs: HTMLElement; log: HTMLElement; logStatus: HTMLElement; more: HTMLButtonElement;
  content: HTMLElement; contentMeta: HTMLElement; contentMore: HTMLButtonElement;
  unit: ForgeUnit; task: ForgeTask; generation: string; eventsLoaded: boolean; eventOffset: number;
  hasMore: boolean; eventBusy: boolean; eventSeq: Set<number>; contentRef?: ForgeRef; contentOffset: number;
  contentBusy: boolean; contentEpoch: number; refsKey: string; lastSeq: number; actions: Map<string, ActionView>;
}
interface ActionView { details: HTMLDetailsElement; title: HTMLElement; state: HTMLElement; time: HTMLElement; mark:HTMLElement; body:HTMLElement; data:ToolDetail; key:string;
  input?:ForgeRef; output?:ForgeRef; payloads:Map<string,{text:string;offset:number;total:number;more:boolean;busy:boolean;error?:string}> }

interface TaskView { details: HTMLDetailsElement; title: HTMLElement; state: HTMLElement; goal: HTMLElement; recovery: HTMLElement; controls: HTMLElement; commands: HTMLElement; units: HTMLElement; views: Map<string, UnitView>; task: ForgeTask }

/** Exported controller is also the production-fragment test seam. */
export function forgePanel(root: HTMLElement, read: Read = readForge, pollMs = 2500, options: PanelOptions = {}) {
  const message = el("p", "muted", "Читаю записи Forge…"); message.setAttribute("role", "status");
  function group(kind: string, name: string) {
    const section = el('section', 'forge-group'); section.dataset.activity = kind; section.hidden = true;
    const teams = el('div', 'forge-teams');
    section.append(el('h4', 'forge-group-title', name), teams);
    return {section, teams};
  }
  const groups = {
    running: group('running', 'В работе'),
    waiting: group('waiting', 'Ожидают'),
    unresolved: group('unresolved', 'Требуют сверки'),
  };
  const recentTeams = el("div", "forge-teams forge-recent-teams");
  const activeReviews=el('div','forge-reviewers'),recentReviews=el('div','forge-reviewers');
  const renderActiveReviews=workActivity(activeReviews,{heading:false}),renderRecentReviews=workActivity(recentReviews,{heading:false});
  const recent = document.createElement('details'); recent.className = 'forge-recent';
  const recentSummary=el('summary');recent.hidden=true;
  recent.append(recentSummary, recentTeams,recentReviews);
  const next = button('Ещё завершённые', () => void loadRecent()); next.hidden = true; recent.append(next);
  const reviewNext=button('Ещё ревьюеры',()=>void loadReviewRecent());reviewNext.hidden=true;recent.append(reviewNext);
  const refreshButton = button("Обновить", () => void refresh());
  const heading = el("div", "forge-heading"); heading.append(el("h3", "section-title", options.compact ? 'Субагенты' : "Команды разработки"), refreshButton);
  if (options.onPlans) heading.append(button('Все планы →', options.onPlans));
  root.className += options.compact ? ' forge-compact' : '';
  root.replaceChildren(heading, message, groups.running.section, groups.waiting.section, groups.unresolved.section, activeReviews, recent);
  const tasks = new Map<string, TaskView>();
  const controllers = new Set<AbortController>();
  let running = false, epoch = 0, timer: ReturnType<typeof setTimeout> | undefined, busy = false;
  const getScope = options.scope || (() => JSON.stringify([cfg.base, cfg.key, cfg.agent]));
  let scope = getScope(), activeRows: ForgeTask[] = [], recentRows: ForgeTask[] = [], nextCursor: string | null = null,
    recentBusy = false, recentPaged = false;
  let reviewers:Reviewer[]=[],recentReviewers:Reviewer[]=[],reviewCursor:string|null=null,reviewHead:string|undefined,reviewBusy=false;
  let forgeError='',recentError='',reviewError='',forgeLoaded=false;
  const pending = new Map<string, { command: Command; feedback: HTMLElement }>();
  const valid = (captured: number) => running && captured === epoch && scope === getScope() && root.isConnected;
  function resetScope() {
    epoch++; for (const controller of controllers) controller.abort(); controllers.clear();
    scope = getScope(); tasks.clear(); pending.clear(); recentTeams.replaceChildren();
    for (const {section, teams} of Object.values(groups)) { section.hidden = true; teams.replaceChildren(); }
    activeRows = []; recentRows = []; nextCursor = null; next.hidden = true; recentBusy = false; recentPaged = false; busy = false;
    reviewers=[];recentReviewers=[];reviewCursor=null;reviewHead=undefined;reviewBusy=false;reviewNext.hidden=true;renderActiveReviews({});renderRecentReviews({});
    forgeError='';recentError='';reviewError='';forgeLoaded=false;recent.hidden=true;recent.open=false;
    message.textContent = 'Читаю записи выбранного агента…';
    message.hidden=false;
  }
  async function request<T>(path: string, body?: unknown): Promise<T> {
    const controller = new AbortController(); controllers.add(controller);
    try { return await read<T>(path, controller.signal, body); }
    finally { controllers.delete(controller); }
  }
  function commandText(c: Command): string {
    if (c.state === "queued") return "Просьба в очереди; действие ещё не подтверждено.";
    if (c.state === "processing") return "Forge принял просьбу; результат ещё не записан.";
    if (c.state === "unknown") return "Результат управления неизвестен. " + (c.reason || "Автоматического повтора нет.");
    if (c.state === "rejected") return "Просьба отклонена: " + (c.reason || "см. запись");
    const result = c.result && typeof c.result === 'object' ? c.result as {status?:string; reason?:string; diagnostic?:{code?:string}} : undefined;
    const hints:Record<string,string> = {
      forge_history_stop_required:'Сначала запроси Stop и дождись его обработки.',
      forge_history_witness_required:'Сначала подготовь восстановление на исходном хосте.',
      forge_history_reboot_required:'После подготовки нужна самостоятельная перезагрузка исходного Linux-хоста.',
      forge_history_host_confirmation_required:'Нужно явное подтверждение исходного хоста выполнения.',
      forge_history_host_changed:'Хост выполнения изменился; это свидетельство к нему не подходит.',
      forge_history_new_execution:'После подготовки появился новый запуск; прежнего свидетельства недостаточно.',
      forge_history_generation_changed:'Участник уже обновился. Перечитай его состояние перед новой просьбой.'
    };
    if(result?.diagnostic?.code){
      const code=result.diagnostic.code;
      return 'Восстановление не подтверждено. '+(hints[code]||'Журнал или свидетельство изменились; требуется проверка сохранённых записей.')+
        ' Исходные байты и неизвестные исходы сохранены. Код: '+code;
    }
    if(result?.reason)return result.reason;
    return "Получена расписка Forge: " + JSON.stringify(c.result ?? c.state);
  }
  async function control(task: ForgeTask, unit: ForgeUnit | undefined, action: string, target: HTMLElement) {
    if(action==='prepare_recovery' && !confirm('Подтверждаешь, что это исходный Linux-хост выполнения? Сохраним точные байты журнала и свидетельство после Stop. Перезагрузку хоста нужно выполнить самостоятельно. Неизвестные исходы действий сохранятся.'))return;
    if(action==='recover' && !confirm('Подтверждаешь восстановление на том же исходном Linux-хосте после его перезагрузки? Проверка должна подтвердить новую загрузку; неизвестные исходы действий сохранятся.'))return;
    const captured = epoch;
    const key = task.id + "/" + (unit?.id || "");
    if (pending.has(key)) return;
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const command: Command = { command_id: Array.from(bytes, value => value.toString(16).padStart(2, "0")).join(""), state: "queued", task_id: task.id, agent_id: unit?.id || "", action };
    if(action==='prepare_recovery'||action==='recover'){
      command.host_binding='verified-local-execution-host';
      command.reason='MiniApp: владелец явно подтвердил исходный Linux-хост выполнения и сохранение исторических исходов';
    }
    pending.set(key, { command, feedback: target });
    target.textContent = "Передаю просьбу…";
    try {
      const response = await request<Command>("/api/forge/control", { ...command, expected_generation: unit?.observation?.generation || "" });
      if (!valid(captured)) return;
      if (response.command_id !== command.command_id) throw Error("Расписка не совпала с просьбой управления");
      pending.set(key, { command: response, feedback: target }); target.textContent = commandText(response);
    } catch (e) {
      if (!valid(captured)) return;
      // Keep exact ID: uncertain delivery must not silently become another stop.
      command.state = "unknown";
      target.textContent = "Результат передачи не подтверждён: " + errorText(e) + ". Обновление прочитает эту же просьбу, не повторяя её.";
    }
  }
  function controls(current: () => [ForgeTask, ForgeUnit | undefined], host: HTMLElement) {
    host.replaceChildren();
    if(options.readOnly&&!options.recovery)return;
    const feedback = el("p", "muted"); feedback.setAttribute("role", "status");
    const [task, unit] = current();
    const terminal = ["done", "completed", "cancelled", "abandoned"].includes(task.status || "");
    const row = el("div", "forge-actions");
    const affected=unit ? !!unit.history_diagnostic || !!unit.recovery?.witness_present || ['unknown','lost','stop_pending'].includes(unit.status||'') : !!task.recovery_units?.length || task.agents.some(u=>!!u.history_diagnostic||!!u.recovery?.witness_present||['unknown','lost','stop_pending'].includes(u.status||''));
    const actions=options.readOnly ? [] : [["pause", "Приостановить"], ["stop", unit ? "Остановить участника" : "Остановить группу"], ["resume", "Возобновить"]];
    if(options.recovery&&affected){
      if(options.readOnly)actions.push(['stop',unit?'Запросить Stop участника':'Запросить Stop группы']);
      actions.push(['prepare_recovery','Подготовить восстановление'],['recover','Восстановить после перезагрузки']);
    }
    if(!actions.length)return;
    for (const [action, title] of actions) {
      const b = button(title, () => { const [task, unit] = current(); void control(task, unit, action, feedback); });
      // Core remains the authority for safe continuation/old generation fences.
      b.disabled = terminal && action === "resume";
      row.append(b);
    }
    host.append(row, feedback);
  }
  function refButton(view: UnitView, title: string, ref: ForgeRef) {
    return button(title, () => {
      view.contentEpoch++; view.contentRef = { ...ref, kind: ref.kind || "payload" }; view.contentOffset = 0;
      view.content.textContent = ""; view.contentBusy = false;
      void loadContent(view);
    });
  }
  async function loadContent(view: UnitView) {
    if (!view.contentRef || view.contentBusy) return;
    const captured = epoch, contentEpoch = view.contentEpoch, ref = view.contentRef, offset = view.contentOffset;
    view.contentBusy = true; view.contentMore.disabled = true;
    try {
      const page = await request<PayloadPage>(query("/api/forge/payload", { task_id: view.task.id, unit_id: view.unit.id, sha256: ref.sha256, kind: ref.kind, offset, limit: 8000 }));
      if (!valid(captured) || contentEpoch !== view.contentEpoch) return;
      if (page.sha256 !== ref.sha256 || page.offset !== offset) throw Error("Страница не совпала с выбранным результатом");
      const end = offset + Array.from(page.text).length;
      if (end > page.total_chars || (page.next_offset !== null ? page.next_offset !== end || end <= offset : end !== page.total_chars)) throw Error('Нарушен Unicode-курсор результата');
      view.content.textContent += page.text;
      view.contentOffset = page.next_offset ?? page.total_chars;
      view.contentMeta.textContent = `SHA-256 ${page.sha256} · прочитано ${view.contentOffset} из ${page.total_chars} знаков`;
      view.contentMore.hidden = page.next_offset === null;
    } catch (e) {
      if (valid(captured) && contentEpoch === view.contentEpoch) view.contentMeta.textContent = "Не прочиталось: " + errorText(e);
    } finally {
      if (contentEpoch === view.contentEpoch) { view.contentBusy = false; view.contentMore.disabled = false; }
    }
  }
  function paintAction(view:UnitView,action:ActionView) {
    const summary=toolSummary(action.data,view.unit.liveness?.state==='alive');
    action.title.textContent=action.data.tool || 'инструмент';
    action.state.textContent=summary.state;action.mark.textContent=summary.icon;action.mark.title=summary.label;
    action.time.textContent=summary.duration;
    action.details.classList.toggle('is-failed',summary.failed);action.details.classList.toggle('is-attention',summary.attention);
    action.body.innerHTML=toolTraceHTML(action.data,action.key,view.task.id+'/'+view.unit.id);
    for(const [tab,ref] of [['args',action.input],['response',action.output]] as const) {
      if(!ref)continue;
      const panel=action.body.querySelector<HTMLElement>(`[data-trace-panel="${tab}"]`)!;
      const state=action.payloads.get(ref.sha256);panel.replaceChildren();
      const content=el('pre','forge-action-payload');content.textContent=state?.text || '';
      const status=el('p','muted',state?.error || (state ? `Прочитано ${state.offset} из ${state.total} знаков` : 'Содержимое доступно из журнала участника.'));
      const more=button(state?.busy?'Читаю…':state?.text?'Прочитать продолжение':'Прочитать '+(tab==='args'?'аргументы':'JSON-ответ'),()=>void loadActionPayload(view,action,ref));
      more.disabled=!!state?.busy;more.hidden=!!state&&!state.more&&!state.error;
      panel.append(content,status,more);
      if(tab==='response')panel.append(el('p','tool-trace-unrecorded','Приписка для модели отдельно в журнале участника не записана.'));
    }
  }
  async function loadActionPayload(view:UnitView,action:ActionView,ref:ForgeRef) {
    let state=action.payloads.get(ref.sha256);
    if(state?.busy || (state&&!state.more&&!state.error))return;
    if(!state){state={text:'',offset:0,total:0,more:true,busy:false};action.payloads.set(ref.sha256,state)}
    const captured=epoch,generation=view.generation,offset=state.offset;state.busy=true;state.error='';paintAction(view,action);
    try {
      const page=await request<PayloadPage>(query('/api/forge/payload',{task_id:view.task.id,unit_id:view.unit.id,sha256:ref.sha256,kind:ref.kind||'payload',offset,limit:8000}));
      if(!valid(captured)||generation!==view.generation||!action.details.isConnected)return;
      const end=offset+Array.from(page.text).length;
      if(page.sha256!==ref.sha256||page.offset!==offset||end>page.total_chars||(page.next_offset===null?end!==page.total_chars:page.next_offset!==end||end<=offset))throw Error('Страница результата не совпала');
      state.text+=page.text;state.offset=end;state.total=page.total_chars;state.more=page.next_offset!==null;
    }catch(e){if(valid(captured)&&generation===view.generation)state.error='Не прочиталось: '+errorText(e)}
    finally{state.busy=false;if(valid(captured)&&generation===view.generation&&action.details.isConnected)paintAction(view,action)}
  }
  async function loadEvents(view: UnitView) {
    if (view.eventBusy) return;
    const captured = epoch, generation = view.generation;
    view.eventBusy = true; view.more.disabled = true;
    try {
      const page = await request<EventPage>(query("/api/forge/events", { task_id: view.task.id, unit_id: view.unit.id, offset: view.eventOffset, after_seq: view.lastSeq, limit: 50, generation }));
      if (!valid(captured) || generation !== view.generation) return;
      if (generation && page.generation !== generation) throw Error('История принадлежит другому поколению');
      let seq = view.lastSeq;
      for (const row of page.events) if (row.seq !== ++seq) throw Error('Нарушена последовательность истории');
      for (const row of page.events) {
        if (view.eventSeq.has(row.seq)) continue;
        view.eventSeq.add(row.seq);
        if (['tool_start','tool_dispatch','tool_execution','tool_model_response','tool_result','tool_failed'].includes(row.kind)) {
          const key=row.call_id ? `${row.generation||generation}:${row.iteration??'legacy'}:${row.call_id}` : `event:${row.seq}`;
          let action=view.actions.get(key);
          if(!action) {
            const details=document.createElement('details');details.className='forge-event forge-action st st-hand tool-row';
            const summary=document.createElement('summary');summary.className='st-line';
            const title=el('code','st-label'),state=el('span','st-state'),time=el('span','st-duration'),mark=el('span','tool-outcome');
            const body=el('div','forge-action-body');summary.append(mark,title,state,time);details.append(summary,body);view.log.append(details);
            action={details,title,state,time,mark,body,key,data:{at:row.at,tool:row.tool},payloads:new Map()};view.actions.set(key,action);
            const own=action;
            details.addEventListener('toggle',()=>{if(details.open&&own.input)void loadActionPayload(view,own,own.input)});
            body.addEventListener('trace-tab-selected',event=>{
              const tab=(event as CustomEvent<string>).detail;
              const ref=tab==='args'?own.input:tab==='response'?own.output:undefined;
              if(ref)void loadActionPayload(view,own,ref);
            });
          }
          if(row.tool)action.data.tool=row.tool;
          if(row.kind==='tool_start'){action.data.at=row.at;action.data.status='running'}
          if(row.kind==='tool_dispatch'&&row.receipt)action.data.execution=row.receipt;
          if(row.kind==='tool_execution'&&row.receipt)(action.data.operations??=[]).push(row.receipt);
          if(['tool_result','tool_failed'].includes(row.kind)){
            action.data.finished_at=row.at;action.data.status=row.kind==='tool_failed'?'failed':'received';
            action.data.outcome=row.outcome||'unknown';action.data.target=row.target;action.data.error=row.error;
            if(row.executions?.length && !action.data.operations?.length)action.data.operations=row.executions;
          }
          if(row.input_ref?.sha256)action.input={...row.input_ref,kind:'payload'};
          if(row.output_ref?.sha256)action.output={...row.output_ref,kind:'payload'};
          paintAction(view,action);
          continue;
        }
        // «Думает» — служебная граница перед ответом модели; ответ сам несёт время и текст.
        if (row.kind === 'model_start') continue;
        const event = ({generation_started:'Запуск участника',model_result:'Ответ модели',completion_deferred:'Продолжает работу',
          control_stopped:'Остановлен по просьбе',model_transport_error:FINISH[row.reason || ''] || 'Сбой связи с моделью',
          model_response_truncated:'Ответ оборван лимитом',model_recovery_stopped:'Сохранена точка продолжения',
          result_published:'Итог опубликован',tool_start:'Вызов',tool_result:'Результат'} as Record<string,string>)[row.kind] || row.kind;
        const time = row.at ? new Date(row.at).toLocaleTimeString('ru-RU', {hour:'2-digit',minute:'2-digit'}) : '';
        const failed = row.kind === 'model_transport_error' || row.kind === 'model_recovery_stopped';
        const ref = row.output_ref?.sha256 ? row.output_ref : row.input_ref?.sha256 ? row.input_ref : undefined;
        const item = document.createElement(ref ? 'details' : 'div') as HTMLElement;
        item.className = `forge-event forge-note st${failed ? ' is-failed' : ''}`;
        const line = el(ref ? 'summary' : 'div', 'st-line');
        line.append(el('span', 'st-label', `${row.tool ? (ACTIONS[row.tool] || row.tool) + ' · ' : ''}${event}${row.retry ? ' · повтор запланирован' : ''}`), el('span', 'st-duration', time));
        item.append(line);
        if (row.error) item.append(el('div', 'st-err', row.error));
        if (ref) {
          const text = el('pre', 'forge-action-payload'), status = el('p', 'muted');
          const more = button('Прочитать продолжение', () => void read());
          more.hidden = true; item.append(text, status, more);
          let offset = 0, busy = false, done = false;
          const read = async () => {
            if (busy || done) return;
            busy = true; more.disabled = true; status.textContent = 'Читаю…';
            const captured = epoch, generation = view.generation;
            try {
              const page = await request<PayloadPage>(query('/api/forge/payload', {task_id: view.task.id, unit_id: view.unit.id, sha256: ref.sha256, kind: 'payload', offset, limit: 8000}));
              if (!valid(captured) || generation !== view.generation) return;
              const end = offset + Array.from(page.text).length;
              if (page.sha256 !== ref.sha256 || page.offset !== offset || end > page.total_chars) throw Error('Страница текста не совпала');
              text.textContent += page.text; offset = end; done = page.next_offset === null;
              status.textContent = done ? '' : `Прочитано ${offset} из ${page.total_chars} знаков`;
              more.hidden = done;
            } catch (e) { status.textContent = 'Не прочиталось: ' + errorText(e); }
            finally { busy = false; more.disabled = false; }
          };
          item.addEventListener('toggle', () => { if ((item as HTMLDetailsElement).open && !offset) void read(); });
        }
        view.log.append(item);
      }
      view.lastSeq=seq;view.eventOffset = page.next_offset; view.hasMore = page.has_more; view.eventsLoaded = true;
      view.logStatus.textContent = view.eventSeq.size ? `Записанных шагов: ${view.eventSeq.size}${page.has_more ? " · есть продолжение" : ""}` : "Записанных шагов пока нет. Это не проверка процесса.";
      if (page.pending_tail) view.logStatus.textContent += " Последняя запись ещё не дописана; перечитаю её.";
      view.more.textContent = page.has_more ? "Следующие шаги" : "Обновить шаги";
    } catch (e) {
      if (valid(captured) && generation === view.generation) view.logStatus.textContent = "История не прочиталась: " + errorText(e);
    } finally { view.eventBusy = false; view.more.disabled = false; }
  }
  function unitView(task: ForgeTask, unit: ForgeUnit): UnitView {
    const details = document.createElement("details"); details.className = "fold forge-unit";
    const summary = document.createElement("summary"), title = el("b"), meta = el("div", "muted");
    const goalSummary = el('div', 'forge-unit-goal'), stateSummary = el('div', 'forge-unit-status');
    const elapsed=el('span','forge-unit-time');
    if (options.compact) summary.append(goalSummary, stateSummary,elapsed);
    else summary.append(title, meta,elapsed);
    const body = el("div", "fold-body"), brief = el("p", "forge-brief"), actions = el("div"), refs = el("div", "forge-actions");
    const log = el("div"), logStatus = el("p", "muted"), content = el("pre", "forge-payload"), contentMeta = el("p", "muted forge-hash");
    const view: UnitView = { details, title, meta, brief, goalSummary, stateSummary, elapsed, controls: actions, refs, log, logStatus,
      more: button("Прочитать шаги", () => void loadEvents(view)), content, contentMeta,
      contentMore: button("Следующие 8000 знаков", () => void loadContent(view)),
      task, unit, generation: unit.observation?.generation || "", eventsLoaded: false, eventOffset: 0, hasMore: false,
      eventBusy: false, eventSeq: new Set(), contentOffset: 0, contentBusy: false, contentEpoch: 0, refsKey: '', lastSeq: 0, actions: new Map() };
    view.contentMore.hidden = true;
    if (options.compact) {
      const observation=document.createElement('details');observation.className='forge-observation';
      observation.append(el('summary','','Подробности участника'),title,meta,brief);
      // Opening an agent reveals its actions first. Identity/ancestry and raw
      // producer observations remain available without filling the roster.
      body.append(logStatus,log,view.more,actions,refs,contentMeta,content,view.contentMore,observation);
    } else body.append(brief, actions, refs, logStatus, log, view.more, contentMeta, content, view.contentMore);
    details.append(summary, body);
    details.addEventListener("toggle", () => { if (details.open && running && !view.eventsLoaded) void loadEvents(view); });
    return view;
  }
  function updateUnit(view: UnitView, task: ForgeTask, unit: ForgeUnit) {
    const generation = unit.observation?.generation || "";
    if (view.generation !== generation) {
      view.log.replaceChildren(); view.eventSeq.clear(); view.actions.clear(); view.lastSeq=0;view.eventOffset = 0; view.eventsLoaded = false; view.hasMore = false;
      // Event journal remains canonical across generations; reset its cursor.
      view.generation = generation;
    }
    view.unit = unit; view.task = task;
    view.details.style.marginLeft = Math.min(unit.depth || 0, 4) * (options.compact ? 8 : 14) + "px";
    const status = !task.activity_counts && unit.status === 'running' && !hasLiveProcess(unit) ? 'unknown' : unit.status;
    const statusText = (FINISH[unit.finish_reason || ''] || label(status)) +
      (unit.continuation_available ? ' · точка продолжения сохранена' : '');
    view.title.textContent = `${unit.role || "участник"} · ${unit.model || "модель не записана"}` +
      (options.compact ? '' : ' · ' + statusText);
    view.goalSummary.textContent = unit.role==='reviewer' ? `Ревью · ${unit.model || unit.id}` : shortGoal(unit.subtask || 'Подзадача не записана.', 85);
    view.goalSummary.title = unit.subtask || 'Подзадача не записана.';
    const acceptance=(task.kind || 'work')==='work' && unit.status==='done' && unit.result_ref
      ? unit.current_disposition ? ACCEPTED[unit.current_disposition] : 'ждёт решения агента' : '';
    view.stateSummary.textContent = acceptance || statusText;
    view.stateSummary.title = view.stateSummary.textContent;
    view.elapsed.textContent=unitDuration(unit);view.elapsed.title='Время от запуска процесса';
    view.stateSummary.setAttribute('data-state', status || 'unknown');
    const o = unit.observation || {};
    const live = unit.liveness;
    const liveText = live?.state === 'alive' ? 'процесс наблюдался живым' : live?.state === 'exited' ? 'выход процесса наблюдался' : live?.state === 'not_started' ? 'процесс ещё не запускался' : 'живость процесса неизвестна';
    view.meta.textContent = `${unit.id} · родитель: ${unit.parent_unit_id || "основная задача"}${unit.ancestry_unknown ? " (связь не подтверждена)" : ""}\n` +
      `${o.phase ? (PHASE[o.phase] || o.phase) + (o.tool ? ": " + o.tool : "") : "фаза не записана"} · запрос: ${label(unit.request_status)} · последняя запись: ${o.observed_at || "нет"} · ${liveText}${live?.observed_at ? ': ' + live.observed_at : ''}` +
      (unit.current_disposition ? " · приёмка: " + (ACCEPTED[unit.current_disposition] || unit.current_disposition) : unit.result_ref ? " · ждёт приёмки" : "") +
      (unit.custody === "unresolved_stop" ? " · остановка не подтверждена" : "") +
      (unit.stale_dispositions ? ` · несовпавших расписок: ${unit.stale_dispositions}` : "");
    const diagnostic=unit.history_diagnostic;
    if(diagnostic){
      view.meta.textContent+='\nВосстановление требует проверки: '+(diagnostic.code||'неизвестная причина')+
        (diagnostic.line!==undefined?' · строка '+diagnostic.line:'')+(diagnostic.offset!==undefined?' · байт '+diagnostic.offset:'')+
        (diagnostic.journal_sha256?'\nSHA-256 журнала: '+diagnostic.journal_sha256:'')+'\nИсходные байты и неизвестные исходы действий сохранены.';
    }
    if(unit.recovery?.witness_present&&!unit.recovery.proven)view.meta.textContent+='\nСвидетельство сохранено. Восстановление требует подтверждённой новой загрузки того же хоста.';
    view.brief.textContent = (options.compact ? (task.goal || task.id) + '\n\n' : '') + (unit.subtask || "Подзадача не записана.");
    // Controls keep their in-flight feedback while the next observation arrives.
    if ((!options.compact||options.recovery) && !view.controls.firstChild) controls(() => [view.task, view.unit], view.controls);
    const refsKey = JSON.stringify([unit.result_ref, unit.request_ref, unit.payload_refs]);
    if (refsKey !== view.refsKey) {
      view.refsKey = refsKey; view.refs.replaceChildren();
      if (unit.result_ref) view.refs.append(refButton(view, "Итог участника", unit.result_ref));
      if (unit.request_ref) view.refs.append(refButton(view, "Полное задание", unit.request_ref));
      const names: Record<string, string> = { diff_ref: "Изменения и дифф", files_ref: "Файлы", checks_ref: "Проверки", review_ref: "Ревью" };
      for (const [name, ref] of Object.entries(unit.payload_refs || {})) view.refs.append(refButton(view, names[name] || name, ref));
    }
  }
  function updateTask(task: ForgeTask, host: HTMLElement) {
    let view = tasks.get(task.id);
    if (!view) {
      const details = document.createElement("details"); details.className = "fold forge-task";
      details.open = !!options.compact && !options.collapsed;
      if (options.collapsed) details.addEventListener("toggle", () => {
        if (details.open && running && !busy) void refresh();
      });
      const summary = document.createElement("summary"), title = el("b"), state = el("span", "muted"), goal = el("p", "forge-brief");
      const body = el("div", "fold-body"), actions = el("div"), commands = el("div", "muted forge-command"), units = el("div");
      summary.append(title, state);
      if (options.compact) {
        const assignment = document.createElement('details'); assignment.className = 'forge-assignment';
        assignment.append(el('summary', '', 'Полное задание команды'), goal); body.append(assignment);
      } else body.append(goal);
      const recovery=el('p','muted forge-meta');recovery.style.whiteSpace='pre-wrap';recovery.style.overflowWrap='anywhere';
      body.append(recovery, actions, commands, units); details.append(summary, body); host.append(details);
      view = { details, title, state, goal, recovery, controls: actions, commands, units, views: new Map(), task }; tasks.set(task.id, view);
    }
    if (view.details.parentNode !== host) host.append(view.details);
    view.task = task;
    view.title.textContent = options.compact ? shortGoal(task.goal || task.id) : (task.goal || task.id).split("\n")[0];
    const counts = activityFor(task);
    const taskState = task.status === 'active' && !counts.running ? 'задача открыта' : label(task.status);
    view.state.textContent = ` · ${taskState}${task.control?.action === "pause" ? " · допуск на паузе" : ""}`+(task.agents.length?` · участников ${task.agents.length}`:'')+(counts.unresolved?` · неподтверждённых исполнений ${counts.unresolved}`:'');
    view.goal.textContent = task.goal || task.id;
    view.recovery.hidden=!task.recovery_units?.length;
    const recoveryDetails=(task.recovery_units||[]).map(row=>{
      const d=row.history_diagnostic;
      return `${row.kind} · ${row.id}: завершение исполнения не подтверждено`+(d?`\n${d.code||'История требует проверки'}${d.line!==undefined?' · строка '+d.line:''}${d.offset!==undefined?' · байт '+d.offset:''}${d.journal_sha256?'\nSHA-256 журнала: '+d.journal_sha256:''}`:'');
    }).join('\n\n');
    view.recovery.textContent = options.compact && !task.agents.length && recoveryDetails
      ? `${shortGoal(task.goal || task.id)}\n${recoveryDetails}` : recoveryDetails;
    if ((!options.compact||options.recovery) && !view.controls.firstChild) controls(() => [view!.task, undefined], view.controls);
    const present = new Set(task.agents.map(a => a.id));
    for (const [id, unit] of view.views) if (!present.has(id)) { unit.details.remove(); view.views.delete(id); }
    for (const unit of task.agents) {
      let row = view.views.get(unit.id);
      if (!row) { row = unitView(task, unit); view.views.set(unit.id, row); view.units.append(row.details); }
      updateUnit(row, task, unit);
      if (view.details.open && row.details.open && (!row.eventsLoaded || !row.hasMore)) void loadEvents(row);
    }
    return view;
  }
  function paintTasks() {
    const rows = [...activeRows, ...recentRows.filter(t => !activeRows.some(a => a.id === t.id))];
    const present = new Set(rows.map(t => t.id));
    for (const [id, view] of tasks) if (!present.has(id)) { view.details.remove(); tasks.delete(id); }
    const visible = new Set<keyof typeof groups>();
    for (const task of activeRows) {
      const {running, unresolved} = activityFor(task);
      const kind = running ? 'running' : unresolved ? 'unresolved' : 'waiting';
      visible.add(kind);
      updateTask(task, groups[kind].teams);
    }
    for (const kind of Object.keys(groups) as (keyof typeof groups)[]) groups[kind].section.hidden = !visible.has(kind);
    for (const task of recentRows) if (!activeRows.some(a => a.id === task.id)) updateTask(task, recentTeams);
    next.hidden = !nextCursor;
    paintReviewers();
  }
  function paintReviewers() {
    const known=new Set([...activeRows,...recentRows].flatMap(task=>task.agents.map(unit=>task.id+'/'+unit.id)));
    const external=(rows:Reviewer[])=>rows.filter(row=>!row.task_id||!row.unit_id||!known.has(row.task_id+'/'+row.unit_id));
    const current=external(reviewers),finishedReviews=external(recentReviewers);renderActiveReviews({reviewers:current});renderRecentReviews({reviewers:finishedReviews});
    reviewNext.hidden=!reviewCursor;
    const counts = activeRows.map(activityFor);
    const runningCount = counts.reduce((total, row) => total + row.running, 0);
    const waitingCount = counts.reduce((total, row) => total + row.waiting, 0);
    const reviewCount = counts.filter(row => row.unresolved).length;
    const headline = [`В работе: ${runningCount}`, waitingCount ? `Ожидают: ${waitingCount}` : '',
      reviewCount ? `Команд для сверки: ${reviewCount}` : ''].filter(Boolean).join(' · ');
    const completed=recentRows.filter(task=>!activeRows.some(active=>active.id===task.id)).reduce((n,task)=>n+task.agents.length,0)+finishedReviews.length;
    recent.hidden=completed===0;recentSummary.textContent=`Завершённые субагенты · ${completed}${nextCursor||reviewCursor?'+':''}`;
    if(recent.hidden)recent.open=false;
    else if(options.single)recent.open=true;
    message.textContent=[forgeError,recentError,reviewError].filter(Boolean).join(' ') || (!forgeLoaded?'Читаю записи Forge…':activeRows.length ? headline : completed || current.length ? '' : 'Субагентов пока нет.');
    message.hidden=!message.textContent;
  }
  async function loadReviewRecent() {
    if(!running||reviewBusy||!reviewCursor)return;
    const captured=epoch,cursor=reviewCursor;reviewBusy=true;reviewNext.disabled=true;
    try {
      const page=await request<WorkActivity>(query('/api/phone/activity',{review_cursor:cursor}));
      if(!valid(captured))return;
      recentReviewers.push(...(page.recent_reviewers||[]).filter(row=>!recentReviewers.some(old=>old.id===row.id)));
      reviewCursor=page.recent_reviewers_cursor||null;reviewError='';paintReviewers();
    }catch(e){if(valid(captured)){reviewError='Не удалось прочитать ревьюеров: '+errorText(e);paintReviewers()}}
    finally{if(captured===epoch){reviewBusy=false;reviewNext.disabled=false}}
  }
  async function loadRecent() {
    if (!running || recentBusy || !nextCursor) return;
    const captured = epoch, cursor = nextCursor; recentBusy = true; next.disabled = true;
    try {
      const page = await request<ActivityPage>(query('/api/forge/tasks', {view: 'active', cursor, limit: 20}));
      if (!valid(captured)) return;
      recentRows.push(...page.recent.filter(row => !recentRows.some(old => old.id === row.id)));
      nextCursor = page.next_cursor; recentPaged = true; recentError='';paintTasks();
    } catch (e) { if (valid(captured)) {recentError = 'Не удалось прочитать завершённые: ' + errorText(e);paintReviewers();} }
    finally { if (captured === epoch) { recentBusy = false; next.disabled = false; } }
  }
  async function refresh() {
    if (!running || !root.isConnected || busy) return;
    if (scope !== getScope()) resetScope();
    clearTimeout(timer);
    const captured = epoch; busy = true;
    try {
      const page = await request<ActivityPage>('/api/forge/tasks?view=active');
      if (!valid(captured)) return;
      if (!Array.isArray(page.active) || !Array.isArray(page.recent)) throw Error("Некорректный список Forge");
      forgeError='';forgeLoaded=true;
      const activeIds = new Set(page.active.filter(t => Object.values(activityFor(t)).some(Boolean)).map(t => t.id));
      activeRows = page.active.filter(task => activeIds.has(task.id));
      const current = new Map(page.recent.map(t => [t.id, t]));
      const overlapsArchive = recentRows.some(task => current.has(task.id));
      for (const task of page.active) if (!activeIds.has(task.id)) current.set(task.id, task);
      recentRows = [...current.values(), ...recentRows.filter(t => !current.has(t.id) && !activeIds.has(t.id))];
      if (!recentPaged || (page.recent.length && !overlapsArchive)) {
        nextCursor = page.next_cursor;
        recentPaged = false;
      }
      paintTasks();
      for (const task of [...activeRows, ...recentRows]) {
        const view = tasks.get(task.id)!;
        if ((!options.compact||options.recovery) && view.details.open) {
          const commands = await request<{commands: Command[]}>(query("/api/forge/control", { task_id: task.id }));
          if (!valid(captured)) return;
          view.commands.textContent = commands.commands.map(c => `${c.agent_id || "Группа"}: ${commandText(c)}`).join("\n");
        }
      }
      for (const [key, entry] of pending) {
        try {
          const current = await request<Command>(query("/api/forge/control", { command_id: entry.command.command_id }));
          if (!valid(captured)) return;
          // Only this exact command may replace its own in-flight feedback.
          if (current.command_id !== entry.command.command_id || pending.get(key) !== entry) continue;
          entry.feedback.textContent = commandText(current);
          if (!["queued", "processing"].includes(current.state)) pending.delete(key);
        } catch { /* Unconfirmed transport is retained; never resubmit effects. */ }
      }
    } catch (e) {
      if (valid(captured)) {forgeError = "Не удалось обновить Forge: " + errorText(e) + (tasks.size ? ". Предыдущие записи сохранены." : "");paintReviewers();}
    } finally {
      if (captured === epoch) {
        busy = false;
        const updating = activeRows.some(task => { const row = activityFor(task); return row.running || row.waiting; });
        if (running && root.isConnected) timer = setTimeout(() => void refresh(), updating || pending.size || forgeError ? pollMs : Math.max(pollMs, 10000));
      }
    }
  }
  return {
    start() { if (scope !== getScope()) resetScope(); if (running) { void refresh(); return; } running = true; epoch++; busy = false; void refresh(); },
    stop() { running = false; epoch++; clearTimeout(timer); for (const controller of controllers) controller.abort(); controllers.clear();
      busy = false; recentBusy = false; next.disabled = false; },
    refresh,
    setReviewers(value:WorkActivity) {
      if(scope!==getScope())resetScope();
      reviewers=value.reviewers||[];
      const incoming=value.recent_reviewers||[],ids=new Set(incoming.map(row=>row.id)),activeIds=new Set(reviewers.map(row=>row.id));
      recentReviewers=[...incoming,...recentReviewers.filter(row=>!ids.has(row.id)&&!activeIds.has(row.id))];
      const head=incoming[0]?incoming[0].id+'@'+incoming[0].finished_at:'';
      if(reviewHead!==head){reviewHead=head;reviewCursor=value.recent_reviewers_cursor||null;}
      paintReviewers();
    },
  };
}
