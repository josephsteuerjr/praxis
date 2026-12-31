// Телефон и мини-апп Telegram — одно приложение на двоих. Прежде всего это
// МОНИТОР агента (слово владельца 07.09): открывается на «Сейчас» — идущий
// ход живьём, кадр, недавние ходы; отдельно «Чаты» (переписка, писать можно
// внутри открытого чата), «Задачи» (агенда с таймерами, доска, субагенты) и
// «Вейки» (пробуждения по расписанию). Разница между телефоном и мини-аппом —
// только вход (QR-пара или initData Telegram) и хостинг.
//
// Транспорт: ключ уезжает в адрес только пока канал не поставил cookie
// `desk_key`, дальше — cookie; на 403 ключ возвращается в адрес. Ручки из
// области окна (ходы, прогоны, задачи) телефон получает, когда канал их
// отдаёт (КОНТРАКТ-B→A §4); на 403 честно говорит «телефону не отдаётся».
import { applyTheme, el, q, toast, type Theme } from "./dom";
import "./version";
import { esc, fmtDay, fmtTime, md } from "./text";
import { setResultFetcher, stepsHTML, type RunDetail } from "./steps";
import contract from "./contract.json";
import { mountUsage, usageShell } from "./usage";
import { artifactCaption, mediaDescriptor, paperMediaHTML, mountPaperMedia } from "./paper-media";
import { artifactBytes, browserSave } from "./paper-transfer";
import { phoneSettings } from './phone-settings';
import { phoneActions } from './phone-actions';
import { mountPraxisControl } from './praxis-control';
import { systemLayout, mountSpeech } from './phone-speech';
import { mountPaperSelects } from './paper-select';
import { apply as applyLook,load as loadLook } from './window/look';

export type Level = "ok" | "live" | "warn" | "error" | "off";

export interface AgentState {
  agent: string;
  owner?: string;
  level: Level;
  phrase: string;
  runner?: { alive: boolean; busy: boolean; run: string; since: number; ever?: boolean };
  brain?: { last_call_at: number | null };
  next_wake?: string | null;
  anatomy?: boolean;
}

export interface Msg {
  timestamp?: string;
  outgoing?: boolean;
  text?: string;
  sender_name?: string;
  system?: boolean;
  kind?: string;
  topic_id?: number | string;
  topic_title?: string;
  media?: string;
  /** Путь ОТ ДЕРЕВА агента и вид вложения — по ним рисуется проигрыватель. */
  media_path?: string;
  media_kind?: string;
  media_name?: string;
  media_size?: number;
  media_original_path?: string;
  media_mime?: string;
  media_error?: string;
}

export interface Room {
  key: string;
  name: string;
  kind: "window" | "telegram";
  live: boolean;
  count: number;
  /** Свежесть последнего хода, мс; 0 — ходов не было. */
  at: number;
}

export interface Run {
  updated_at?: string;
  id: string;
  kind: string;
  status: string;
  terminal_status?: string;
  chat_id?: string | number | null;
  chat_title?: string;
  goal_head?: string;
  created_at?: string;
}

/** Чем кончился обмен на ключ. */
export type Redeem = "ok" | "spent" | "closed" | "broke" | "offline" | "foreign" | "none";

export interface PhoneAuth {
  storageKey: string;
  hasCredential(): boolean;
  redeem(): Promise<{ result: Redeem; key?: string; agent?: string }>;
  pairScreen(pair: Redeem | null): { title: string; text: string; retry: boolean };
}

export interface PhoneOptions {
  auth: PhoneAuth;
  platform: "web" | "telegram";
  requests?: (read:<T>(path:string, signal:AbortSignal)=>Promise<T>)=>void;
  forge?: (screen: HTMLElement, request: <T>(path:string, body?:unknown, signal?:AbortSignal)=>Promise<T>,
           scope:()=>string) => { pause():void; resume():void; close():void; back():boolean };
  base?: string;
  agentFallback?: string;
  sign?: string;
  onSheet?(open: boolean): void;
  theme?: () => Theme;
}

export interface PhoneApp {
  closeSheet(): void;
  sheetOpen(): boolean;
  /** Кнопка «назад» платформы: из открытого чата — к списку, из листа — закрыть. */
  back(): boolean;
}

type Tab = "now" | "chats" | "tasks" | "wakes" | "system";

const WINDOW_ROOM: string = contract.rooms.default;
const WINDOW_PREFIX: string = contract.rooms.pattern.replace(/^\^/, "").split("[")[0];
/** Старый ключ комнаты окна (до 10.09.2026) — `contract.rooms.legacy`, см. window/state.ts. */
const LEGACY_WINDOW_KEY: string = contract.rooms.legacy;
const isWindowRoom = (key: string) => key === WINDOW_ROOM || key === LEGACY_WINDOW_KEY || key.startsWith(WINDOW_PREFIX);

export class Denied extends Error {}
export class Offline extends Error {}
export class Broke extends Error {}

export function remembered(name: string): string {
  try {
    return localStorage.getItem(name) || "";
  } catch {
    return "";
  }
}

export function remember(name: string, value: string): void {
  try {
    if (value) localStorage.setItem(name, value);
    else localStorage.removeItem(name);
  } catch {
    // приватный режим: живём без хранилища
  }
}

const ICON = {
  now: '<path d="M3.5 10h3l2-5 3 10 2-5h3"/>',
  chats: '<path d="M4 5.5h12v8H8l-4 3z"/>',
  tasks: '<rect x="3.5" y="4" width="13" height="12" rx="2"/><path d="M6.5 2.8v2.5M13.5 2.8v2.5M6.5 8h7M6.5 11h4"/>',
  wakes: '<circle cx="10" cy="10.5" r="5.5"/><path d="M10 7.5v3l2 1.5M6 3.5 3.5 5.5M14 3.5l2.5 2"/>',
  system: '<rect x="3.5" y="4.5" width="13" height="5" rx="1.5"/><rect x="3.5" y="11" width="13" height="4.5" rx="1.5"/><path d="M6.2 7h.01M6.2 13.2h.01"/>',
  more: '<circle cx="5" cy="10" r="1.4"/><circle cx="10" cy="10" r="1.4"/><circle cx="15" cy="10" r="1.4"/>',
  send: '<path d="M10 15.5v-11M5.8 8.7 10 4.5l4.2 4.2"/>',
  attach: '<path d="M13.5 7.2 8.3 12.4a1.6 1.6 0 0 1-2.3-2.3l5.6-5.6a3 3 0 0 1 4.2 4.2l-6 6a4.4 4.4 0 0 1-6.2-6.2L9.2 3"/>',
  back: '<path d="M12.5 4.5 7 10l5.5 5.5"/>',
};

const TABS: Array<[Tab, string]> = [
  ["now", "Сейчас"],
  ["chats", "Чаты"],
  ["tasks", "Задачи"],
  ["wakes", "Пробуждения"],
  // Пятая вкладка — управление в кармане: перезапустить упавшее, посмотреть ошибки,
  // сменить модель. Она появляется, только если рядом с каналом объявлена
  // служба управления; у телефона к домашней Элен её нет, и вкладка молчит об
  // этом словами, а не пустым экраном.
  ["system", "Система"],
];

const RUN_KIND: Record<string, string> = {
  chat_turn: "сообщение",
  wake: "пробуждение",
  task_window: "окно задачи",
  moderation: "модерация",
};

const AGENDA_KIND: Record<string, string> = {
  wake: "будильник",
  window: "окно",
  message: "доставка",
  note: "записка",
  email: "письмо",
};

export function mountPhone(root: HTMLElement, opts: PhoneOptions): PhoneApp {
  applyTheme(opts.theme ? opts.theme() : "system");
  applyLook(loadLook());
  if(opts.theme)applyTheme(opts.theme());
  const base = (opts.base || "").replace(/\/+$/, "");

  // ---------------------------------------------------------------- DOM
  root.innerHTML = `
    <header id="top">
      <div class="top-main">
        <div class="top-name" id="top-name">Агент</div>
        <div class="top-state" id="top-state"><span class="state-dot"></span><span id="top-phrase">Подключение…</span></div>
      </div>
      <div class="top-btns">
        <button class="icon-btn" id="btn-more" type="button" aria-label="Ещё"><svg viewBox="0 0 20 20" aria-hidden="true">${ICON.more}</svg></button>
      </div>
    </header>
    <section id="screen" class="screen"></section>
    <footer id="composer" class="composer" hidden>
      <div id="composer-target" class="composer-target"></div>
      <div id="composer-files" class="composer-files" hidden></div>
      <div class="composer-row">
        <button id="attach" class="attach" type="button" aria-label="Приложить картинку"><svg viewBox="0 0 20 20" aria-hidden="true">${ICON.attach}</svg></button>
        <input id="attach-input" type="file" multiple hidden>
        <textarea id="say" rows="1" placeholder="Написать…" enterkeyhint="send"></textarea>
        <button id="send" class="send" type="button" aria-label="Отправить"><svg viewBox="0 0 20 20" aria-hidden="true">${ICON.send}</svg></button>
      </div>
    </footer>
    <nav id="tabs" class="tabs" aria-label="Разделы">${TABS.map(
      ([id, label]) => `<button type="button" class="tab" data-tab="${id}"><svg viewBox="0 0 20 20" aria-hidden="true">${ICON[id]}</svg><span>${label}</span></button>`,
    ).join("")}</nav>
    <div id="veil" class="veil" hidden></div>
    <div id="sheet" class="sheet" hidden><div class="sheet-grip"></div><div class="sheet-head" id="sheet-head"></div><div class="sheet-body" id="sheet-body"></div></div>
    <div id="pair" class="pair" hidden></div>
    <div id="toast" class="toast" hidden></div>`;

  const topName = q<HTMLElement>("#top-name", root);
  const topState = q<HTMLElement>("#top-state", root);
  const topPhrase = q<HTMLElement>("#top-phrase", root);
  const screen = q<HTMLElement>("#screen", root);
  const composer = q<HTMLElement>("#composer", root);
  const say = q<HTMLTextAreaElement>("#say", root);
  const send = q<HTMLButtonElement>("#send", root);
  const target = q<HTMLElement>("#composer-target", root);
  const tabsNav = q<HTMLElement>("#tabs", root);
  const veil = q<HTMLElement>("#veil", root);
  const sheet = q<HTMLElement>("#sheet", root);
  const sheetHead = q<HTMLElement>("#sheet-head", root);
  const sheetBody = q<HTMLElement>("#sheet-body", root);
  const pairBox = q<HTMLElement>("#pair", root);

  // ---------------------------------------------------------------- состояние
  let key = remembered(opts.auth.storageKey);
  let agent = opts.agentFallback || "Агент";
  let tab: Tab = "now";
  /** Открытый чат на вкладке «Чаты»; "" — список. */
  let room = "";
  let roomName = "";
  let rooms: Room[] = [];
  let runs: Run[] = [];
  let state: AgentState | null = null;
  let running = false;
  let sendKey = true;
  let cookieWorks = true;
  const evOpen = new Set<string>();
  const evCache = new Map<string, RunDetail>();
  /** run_id -> слово агента, заметка границы и собеседник (из chat-turns комнат). */
  const words = new Map<string, { out: string; note: string; who: string }>();
  /** Ручки, которые канал телефону не отдаёт (403). */
  const closed = new Set<string>();
  let gen = 0;

  const foreign = () => !!state && state.anatomy === false && !state.runner?.alive;

  // ---------------------------------------------------------------- транспорт
  function withKey(path: string): string {
    const full = base + path;
    if (!key || !sendKey) return full;
    return full + (path.includes("?") ? "&" : "?") + "key=" + encodeURIComponent(key);
  }

  async function call(path: string, init?: RequestInit): Promise<Response> {
    let r: Response;
    try {
      r = await fetch(withKey(path), init);
    } catch {
      throw new Offline("нет связи");
    }
    if (r.status === 403 && !sendKey && key) {
      sendKey = true;
      cookieWorks = false;
      try {
        r = await fetch(withKey(path), init);
      } catch {
        throw new Offline("нет связи");
      }
    }
    if (r.status === 403) throw new Denied("нет доступа");
    if (!r.ok) {
      const text=await r.text();let detail='';
      try{detail=JSON.parse(text).error||''}catch{/* non-JSON refusal */}
      throw new Broke(detail||path+': '+r.status);
    }
    if (sendKey && key && cookieWorks) sendKey = false;
    return r;
  }

  async function api<T = unknown>(path: string): Promise<T> {
    const r = await call(path);
    try {
      return (await r.json()) as T;
    } catch {
      throw new Broke(path + ": не разобрал ответ");
    }
  }

  async function post<T = unknown>(path: string, body: unknown): Promise<T> {
    const r = await call(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    try {
      return (await r.json()) as T;
    } catch {
      throw new Broke(path + ": не разобрал ответ");
    }
  }

  /** Адрес файла из дерева агента для `<audio>`/`<img>`.
   *
   * ⚠ За этим адресом браузер идёт САМ, мимо `call`, — значит ни повтора с
   * ключом, ни куки-догадки тут не будет. Поэтому ключ кладём в адрес всегда,
   * когда он есть: иначе тег молча покажет пустоту, и это читалось бы как
   * «файла нет», а не как «не пустили». Так же устроен и адрес в окне.
   */

  /** Вложение реплики: звук — проигрывателем, картинка — картинкой, иначе ссылкой.
   *
   * Пусто, если пути от дерева нет: файл СНАРУЖИ дерева каналом не отдаётся, и
   * подсовывать ему адрес значило бы обещать то, чего не будет. Для такого
   * остаётся прежняя строка с именем.
   */
  function mediaBlock(m: Msg): string {
    const rel = String(m.media_path || "").trim();
    if (!rel) return "";
    return paperMediaHTML(mediaDescriptor(m)!);
  }
  const artifact = (path: string) => withKey("/api/media?path=" + encodeURIComponent(path) + "&preview=1");
  const disposeMedia = mountPaperMedia(root, { key: m => artifact(m.path), bytes: m => artifactBytes(artifact(m.path)), save: browserSave });
  const disposeSelects=mountPaperSelects(root);
  window.addEventListener('pagehide',e=>{if(!e.persisted){disposeMedia();disposeSelects()}},{once:true});

  /** Ручка из области окна: 403 запоминаем и больше не спрашиваем. null — не отдаётся / не прочиталось. */
  async function scoped<T>(path: string, mark: string): Promise<T | null> {
    if (closed.has(mark)) return null;
    try {
      return await api<T>(path);
    } catch (e) {
      if (e instanceof Denied) closed.add(mark);
      return null;
    }
  }

  setResultFetcher((run, rid) => scoped(`/api/run/${encodeURIComponent(run)}/result/${encodeURIComponent(rid)}`, "run"));

  const notGiven = (what: string) =>
    `<div class="empty"><b>${esc(what)} телефону пока не отдаются</b>Канал откроет их телефону по контракту 0.3.3; в окне на компьютере они есть.</div>`;

  // ---------------------------------------------------------------- запуски и живой ход
  const recent = (r: Run, minutes = 30) => {
    const at = new Date(r.updated_at || r.created_at || "").getTime();
    return !isNaN(at) && Date.now() - at < minutes * 60_000;
  };
  const runLive = (r: Run) => r.status === "running" && (foreign() ? recent(r) : !!state?.runner?.busy && state?.runner?.run === r.id);
  const roomKey = (r: Run) => {
    const k = String(r.chat_id ?? "");
    return k === LEGACY_WINDOW_KEY ? WINDOW_ROOM : k;
  };
  const liveRun = (): Run | undefined => runs.find((r) => runLive(r));

  async function loadRuns(): Promise<void> {
    const got = await scoped<Run[]>("/api/runs?limit=80", "runs");
    if (got) {
      for (const r of got) if (runs.find(old => old.id === r.id)?.status !== r.status) evCache.delete(r.id);
      runs = got;
    }
  }

  async function runDetail(id: string, fresh = false): Promise<RunDetail | undefined> {
    if (!fresh && evCache.has(id)) return evCache.get(id);
    const d = await scoped<RunDetail>("/api/run/" + encodeURIComponent(id), "run");
    if (d) evCache.set(id, d);
    return d || undefined;
  }

  function runLabel(r: Run): string {
    return r.goal_head || `${RUN_KIND[r.kind] || r.kind} · ${fmtTime(r.created_at)}`;
  }

  function runRow(r: Run, opts2: { showRoom?: boolean } = {}): string {
    const status = r.terminal_status || r.status || "";
    const dot = runLive(r) ? "live" : status === "failed" ? "failed" : "";
    const who = (words.get(r.id)?.who || "").trim();
    const roomTitle = opts2.showRoom && r.chat_title ? r.chat_title : "";
    // В личке собеседник и комната — одно имя: не повторять.
    const sub = [RUN_KIND[r.kind] || r.kind, roomTitle, who && who !== roomTitle ? who : ""].filter(Boolean).join(" · ");
    return `<div class="ev ${evOpen.has(r.id) ? "open" : ""}" data-ev="${esc(r.id)}">
      <button type="button" class="ev-head" aria-expanded="${evOpen.has(r.id)}" aria-controls="run-${esc(r.id)}"><span class="ev-title">${esc(runLabel(r))}</span><span class="ev-time">${fmtDay(r.created_at) === "Сегодня" ? "" : fmtDay(r.created_at) + " "}${fmtTime(r.created_at)}</span><span class="dot ${dot}"></span><span class="ev-chevron" aria-hidden="true">›</span></button>
      ${sub ? `<div class="ev-sub">${esc(sub)}</div>` : ""}
      <div class="ev-steps" id="run-${esc(r.id)}" ${evOpen.has(r.id) ? "" : "hidden"}></div></div>`;
  }

  /** Оживить раскрывающиеся ходы внутри узла. */
  function bindRuns(box: HTMLElement, _redraw: () => void) {
    for (const node of box.querySelectorAll<HTMLElement>(".ev[data-ev]")) {
      const id = node.dataset.ev!;
      const head = node.querySelector<HTMLButtonElement>(".ev-head")!;
      const steps = node.querySelector<HTMLElement>(".ev-steps")!;
      const load = () => {
        steps.innerHTML = '<div class="muted">читаю шаги…</div>';
        void runDetail(id).then((d) => {
          if (!steps.isConnected) return;
          steps.innerHTML = d ? stepsHTML(d) : closed.has("run") ? '<div class="muted">шаги телефону пока не отдаются</div>' : '<div class="muted">шаги не прочитались</div>';
        });
      };
      head.addEventListener("click", () => {
        const open = !evOpen.has(id);
        if (open) evOpen.add(id); else evOpen.delete(id);
        node.classList.toggle("open", open);
        head.setAttribute("aria-expanded", String(open));
        steps.hidden = !open;
        if (open) load();
      });
      if (evOpen.has(id)) load();
    }
    for (const a of box.querySelectorAll<HTMLElement>("[data-room]")) {
      a.addEventListener("click", () => openRoom(a.dataset.room!, a.dataset.roomName || a.dataset.room!));
    }
  }

  // ---------------------------------------------------------------- шапка
  function foreignPhrase(): { level: Level; phrase: string } {
    const live = runs.find((r) => r.status === "running" && recent(r));
    if (live) return { level: "live", phrase: "Ведёт ход" + (live.chat_title ? ` · ${live.chat_title}` : "") };
    const at = state?.brain?.last_call_at;
    if (!at) return { level: "warn", phrase: "Вызовов модели ещё не было" };
    const min = (Date.now() / 1000 - at) / 60;
    const age = min < 1 ? "только что" : min < 60 ? `${Math.round(min)} мин назад` : `${Math.round(min / 60)} ч назад`;
    return min < 15 ? { level: "ok", phrase: `На связи · модель отвечала ${age}` } : { level: "warn", phrase: `Модель молчит · ${age}` };
  }

  type Access = "ok" | "denied" | "offline";

  async function renderState(): Promise<Access> {
    try {
      const s = await api<AgentState>("/api/state");
      const wasLive = !!liveRun();
      state = s;
      const named = s.anatomy === false && opts.agentFallback ? opts.agentFallback : s.agent;
      if (named) agent = named;
      const win = rooms.find((r) => r.key === WINDOW_ROOM);
      if (win) win.name = agent;
      if (room === WINDOW_ROOM) roomName = agent;
      document.title = agent;
      paintTop();
      if (tab === "now" && wasLive !== !!liveRun()) void renderNow();
      return "ok";
    } catch (e) {
      topState.dataset.level = "off";
      if (e instanceof Denied) {
        topPhrase.textContent = "Нет ключа";
        return "denied";
      }
      topPhrase.textContent = e instanceof Broke ? "Компьютер ответил ошибкой" : "Нет связи";
      return "offline";
    }
  }

  function paintTop() {
    topName.textContent = agent;
    topName.classList.add("hand");
    if (!state) return;
    const f = foreign() ? foreignPhrase() : { level: state.level, phrase: state.phrase };
    topState.dataset.level = f.level;
    topPhrase.textContent = f.phrase;
    const activity=screen.querySelector<HTMLElement>('[data-system-state]');
    if(activity){
      const current=liveRun();
      activity.textContent=current?runLabel(current):state.runner?.busy?'Идёт ход':
        state.next_wake?'Пробуждение в '+(fmtTime(state.next_wake)||state.next_wake):
        state.runner?.alive?'Нет активного хода':'Состояние и история ходов';
      activity.dataset.level=current?'live':f.level;
    }
    const nowTab = tabsNav.querySelector<HTMLElement>('.tab[data-tab="now"]');
    nowTab?.querySelector(".live-mark")?.remove();
    if (liveRun()) nowTab?.append(el("span", "live-mark"));
  }

  // ---------------------------------------------------------------- вкладки
  let disposePraxisControl:(()=>void)|undefined;
  let systemEpoch=0;
  function showTab(next: Tab) {
    disposePraxisControl?.();disposePraxisControl=undefined;
    tab = next;
    if (next !== "chats") room = "";
    for (const b of tabsNav.querySelectorAll<HTMLElement>(".tab")) b.setAttribute("aria-current", String(b.dataset.tab === next));
    composer.hidden = !(tab === "chats" && room);
    screen.scrollTop = 0;
    render();
  }
  for (const b of tabsNav.querySelectorAll<HTMLElement>(".tab")) b.addEventListener("click", () => showTab(b.dataset.tab as Tab));

  // Кнопки вкладки «Система» — делегированием на экран: разметка перерисовывается
  // целиком, и вешать слушателей на каждую кнопку значило бы копить их пачками.
  screen.addEventListener("click", async (ev) => {
    const spot = (ev.target as HTMLElement).closest<HTMLElement>(
      "[data-restart-box],[data-box-log],[data-brain-apply],[data-interrupt],[data-open-agent-settings],[data-owner-telegram]");
    if (!spot) return;
    if(spot.hasAttribute('data-open-agent-settings')){openSettings();return;}
    const note = screen.querySelector<HTMLElement>("#sys-note");
    const view = screen.querySelector<HTMLPreElement>("#sys-log");
    const say = (text: string, bad = false) => {
      if (!note) return;
      spot.closest('.task-row')?.append(note);
      note.className = bad ? "err" : "muted";
      note.textContent = text;
    };
    if (spot instanceof HTMLButtonElement && spot.hasAttribute("data-owner-telegram")) {
      const enabled = spot.dataset.ownerTelegram === "on";
      const row = spot.closest<HTMLElement>("[data-owner-telegram-row]");
      if (!row) return;
      spot.disabled = true;
      row.setAttribute("aria-busy", "true");
      row.querySelector("[data-service-state]")!.textContent = enabled ? "Запускается" : "Останавливается";
      try {
        const result = await post<OwnerTelegramState>("/api/services/owner-telegram", { enabled });
        if (!row.isConnected) return;
        const state = !result.ok && !result.state ? { ...result, state: "error" } : result;
        paintOwnerTelegram(row, state, true);
      } catch {
        if (row.isConnected) paintOwnerTelegram(row, { available: true, enabled: !enabled, state: "unavailable" }, true);
      } finally {
        row.removeAttribute("aria-busy");
      }
      return;
    }
    if (spot.hasAttribute("data-interrupt")) {
      say("прошу остановить ход…");
      try {
        const answer = await post<{ ok: boolean; note: string }>("/api/interrupt", {
          scope: spot.getAttribute("data-interrupt") || "all" });
        say(answer.note, !answer.ok);
      } catch (e) {
        say(e instanceof Denied ? "прерывание этому телефону не разрешено" : "не дошло", true);
      }
      return;
    }
    const logName = spot.getAttribute("data-box-log");
    if (logName && view) {
      const errors = spot.hasAttribute("data-errors");
      view.hidden = false;
      view.textContent = "читаю…";
      try {
        const got = await api<{ ok: boolean; text?: string; note?: string }>(
          `/api/container-log/${encodeURIComponent(logName)}?lines=120${errors ? "&errors=1" : ""}`);
        view.textContent = got.ok
          ? got.text || (errors ? "ошибок в хвосте журнала нет" : "(пусто)")
          : got.note || "журнал не прочитался";
      } catch (e) {
        view.textContent = e instanceof Denied ? "журналы телефону не отдаются" : "не прочиталось";
      }
      return;
    }
    const boxName = spot.getAttribute("data-restart-box");
    if (boxName) {
      say(`перезапускаю ${boxName}…`);
      try {
        const answer = await post<{ ok: boolean; note: string }>("/api/containers/restart", { name: boxName });
        say(answer.note, !answer.ok);
        if(answer.ok)setTimeout(async()=>{
          if(!spot.isConnected)return;
          const data=await scoped<{containers?:Array<{name:string;status:string;up:boolean}>}>('/api/containers','containers');
          const box=spot.closest<HTMLElement>('[data-box]');
          const current=data?.containers?.find(c=>c.name===box?.dataset.box);
          const status=box?.querySelector('span');
          if(current&&status){status.textContent=current.status;status.className=current.up?'muted':'err'}
        },3000);
      } catch (e) {
        say(e instanceof Denied ? "перезапуск этому телефону не разрешён" : "не дошло", true);
      }
      return;
    }
    const role = spot.getAttribute("data-brain-apply");
    if (role) {
      const form = screen.querySelector<HTMLElement>(`[data-brain-form="${role}"]`);
      const fields: Record<string, string | boolean> = {};
      form?.querySelectorAll<HTMLInputElement | HTMLSelectElement>("[data-f]").forEach((el) => {
        const key = el.getAttribute("data-f") || "";
        if (key && el.value.trim() !== (el.getAttribute("data-was") ?? "")) {
          fields[key] = role === "images" && key === "enabled" ? el.value === "true" : el.value.trim();
        }
      });
      if (!Object.keys(fields).length) {
        say("ничего не изменено");
        return;
      }
      say(role === "images" ? "сохраняю настройки изображений…" : `меняю роль ${role}: ${Object.keys(fields).join(", ")}…`);
      try {
        const answer = await post<{ ok: boolean; note?: string }>("/api/brain", { role, fields });
        say(answer.ok
          ? role === "images" ? answer.note || "настройки изображений сохранены"
            : `${role}: ${Object.entries(fields).map(([k, v]) => `${k}=${v || "—"}`).join(", ")}. ${answer.note || ""}`
          : answer.note || "не вышло", !answer.ok);
        if(answer.ok){
          form?.querySelectorAll<HTMLInputElement|HTMLSelectElement>('[data-f]').forEach(input=>{
            const key=input.dataset.f||''; if(key in fields) input.dataset.was=String(fields[key]);
          });
          if(role==='voice'&&form?.isConnected){
            const saved=(key:string)=>form.querySelector<HTMLElement>(`[data-f="${key}"]`)?.dataset.was;
            form.querySelector('.task-head .muted')!.textContent=`${saved('framework')} · ${saved('model')}`;
            const roles=screen.querySelectorAll('[data-thinking] [data-brain-form]');
            if(roles[0]===form&&!screen.querySelector('[data-brain-form="main"]')){
              screen.querySelector('[data-hint="thinking"]')!.textContent=saved('model')||'';
            }
            form.dispatchEvent(new Event('voice-role-change',{bubbles:true}));
          }
          if(role==='images'&&form){
            screen.querySelector('[data-hint="images"]')!.textContent=
              form.querySelector<HTMLSelectElement>('[data-f="enabled"]')?.value==='true'?
                form.querySelector<HTMLInputElement>('[data-f="model"]')!.value:'Генерация выключена';
          }
        }
      } catch (e) {
        say(e instanceof Denied ? "смена модели этому телефону не разрешена" : "не дошло", true);
      }
    }
  });

  let forgeView: ReturnType<NonNullable<PhoneOptions["forge"]>> | undefined;
  function render() {
    forgeView?.close();
    forgeView = undefined;
    if(tab!=="now")nowView?.stop();
    const my = ++gen;
    const guard = () => my === gen;
    if (tab === "now") void renderNow(guard);
    else if (tab === "chats") void (room ? renderRoom(guard) : renderChats(guard));
    else if (tab === "tasks" && opts.forge) {
      forgeView = opts.forge(screen, settingsRequest, () => base + "\n" + key);
      if (sheetKind || document.hidden) forgeView.pause();
    }
    else if (tab === "tasks") void renderTasks(guard);
    else if (tab === "system") void renderSystem(guard);
    else void renderWakes(guard);
  }

  // ---------------------------------------------------------------- «Сейчас»
  let liveTimer = 0;
  let nowRoot:HTMLElement|undefined,nowView:ReturnType<typeof phoneActions>|undefined;
  async function renderNow(guard:()=>boolean=()=>tab==='now') {
    if(!guard()||tab!=='now')return;
    if(!nowRoot?.isConnected) {
      nowView?.stop();nowRoot=el('section');
      const usage=el('section','now-usage');usage.innerHTML=usageShell(true);
      screen.replaceChildren(usage,nowRoot);mountUsage(usage,api);
      if(opts.requests){
        const launch=el("button","rq-launch","Запрос к модели");
        launch.type="button";launch.append(el("span","","Ход и шаг →"));
        launch.onclick=()=>opts.requests?.(<T>(path:string,signal:AbortSignal)=>settingsRequest<T>(path,undefined,signal));
        screen.prepend(launch);
      }
      nowView=phoneActions(nowRoot,settingsRequest,()=>base+'\n'+key,
        undefined,{history:true,onAgents:opts.forge ? () => showTab("tasks") : undefined,onReset:(id,status)=>{
          runs=runs.map(run=>run.id===id?{...run,status}:run);
          if(state?.runner?.run===id)state={...state,runner:{...state.runner,busy:false,run:''}};
          paintTop();
        }});
    }
    if(!sheetKind&&!document.hidden)nowView!.start();
  }
  async function refreshLive(){await renderNow()}

  // ---------------------------------------------------------------- «Чаты»
  async function loadRooms(): Promise<void> {
    let chats: Array<{ peer_id: string; title?: string; kind?: string; messages?: number; mtime_ns?: number | string }>;
    try {
      chats = await api("/api/chats");
    } catch {
      return;
    }
    const next: Room[] = [{ key: WINDOW_ROOM, name: agent, kind: "window", live: false, count: 0, at: 0 }];
    for (const c of chats) {
      const k = String(c.peer_id);
      if (k === WINDOW_ROOM || k === LEGACY_WINDOW_KEY) continue;
      const kind: Room["kind"] = c.kind === "window" || (c.kind !== "telegram" && isWindowRoom(k)) ? "window" : "telegram";
      next.push({ key: k, name: c.title || (kind === "window" ? "Новый чат" : "Без названия"), kind, live: false, count: c.messages || 0, at: Number(c.mtime_ns) / 1e6 || 0 });
    }
    for (const r of runs) {
      if (r.kind !== "chat_turn" || r.chat_id == null) continue;
      const k = roomKey(r);
      let found = next.find((x) => x.key === k);
      if (!found && isWindowRoom(k)) continue;
      if (!found) {
        found = { key: k, name: r.chat_title || (isWindowRoom(k) ? "Новый чат" : "Без названия"), kind: isWindowRoom(k) ? "window" : "telegram", live: false, count: 0, at: 0 };
        next.push(found);
      }
      const at = new Date(r.created_at ?? "").getTime();
      if (!isNaN(at) && at > found.at) found.at = at;
      if (runLive(r)) found.live = true;
    }
    rooms = next.sort((a, b) => (a.kind === b.kind ? b.at - a.at : a.kind === "window" ? -1 : 1));
    const cur = rooms.find((r) => r.key === room);
    if (cur) roomName = cur.name;
    if (tab === "chats" && !room) void renderChats();
  }

  async function renderChats(guard: () => boolean = () => tab === "chats" && !room) {
    if (!rooms.length) await loadRooms();
    if (!guard()) return;
    const nodes: HTMLElement[] = [];
    let group = "";
    for (const r of rooms) {
      if (r.kind === "telegram" && group !== "telegram") {
        group = "telegram";
        nodes.push(el("div", "rooms-group", "Telegram"));
      }
      const b = el("button", "room");
      b.type = "button";
      const when = r.at ? (fmtDay(new Date(r.at).toISOString()) === "Сегодня" ? fmtTime(new Date(r.at).toISOString()) : fmtDay(new Date(r.at).toISOString())) : "";
      b.innerHTML = `<span class="dot ${r.live ? "live" : ""}"></span><span class="room-name${r.key === WINDOW_ROOM ? " hand" : ""}">${esc(r.name)}</span><span class="room-count">${esc(when)}</span>`;
      b.addEventListener("click", () => openRoom(r.key, r.name));
      nodes.push(b);
    }
    screen.replaceChildren(el("div", "screen-title", "Чаты"), ...nodes);
    composer.hidden = true;
  }

  function openRoom(key2: string, name: string) {
    tab = "chats";
    room = key2;
    roomName = name;
    lastFeed = "";
    feedReady = false;
    for (const b of tabsNav.querySelectorAll<HTMLElement>(".tab")) b.setAttribute("aria-current", String(b.dataset.tab === "chats"));
    closeSheet();
    syncComposer();
    composer.hidden = false;
    render();
    bumpFeed();
    // Открытый чат — «внутренний» экран: платформе (Telegram) нужна кнопка «назад».
    opts.onSheet?.(true);
  }

  // Ссылки с карточки хода (steps.ts): открыть место в чате / надиктовать просьбу агенту в композер.
  let pendingJump = "";
  const roomByKey = (key: string) => {
    const k = key === LEGACY_WINDOW_KEY || key === WINDOW_ROOM ? WINDOW_ROOM : key;
    return { key: k, name: rooms.find((r) => r.key === k)?.name || (isWindowRoom(k) ? agent : k) };
  };
  window.addEventListener("steps-open", (e) => {
    const d = (e as CustomEvent<{ room: string; at: string }>).detail;
    const r = roomByKey(d.room);
    pendingJump = d.at;
    openRoom(r.key, r.name);
  });
  window.addEventListener("steps-compose", (e) => {
    const d = (e as CustomEvent<{ room: string; text: string }>).detail;
    const r = roomByKey(d.room);
    openRoom(r.key, r.name);
    window.setTimeout(() => { say.value = d.text; say.dispatchEvent(new Event("input")); say.focus(); }, 250);
  });

  let lastFeed = "";
  let feedReady = false;

  async function readArchive(peer: string): Promise<Msg[]> {
    return api<Msg[]>("/api/chat/" + encodeURIComponent(peer) + "?n=120");
  }

  async function renderRoom(guard: () => boolean = () => tab === "chats" && !!room) {
    if (!screen.querySelector("#feed")) {
      screen.innerHTML = `<div class="back-row"><button type="button" class="back" id="back-rooms"><svg viewBox="0 0 20 20" aria-hidden="true">${ICON.back}</svg>Чаты</button><span class="back-title">${esc(roomName)}</span></div><div id="feed" class="feed-in"></div>`;
      q("#back-rooms", screen).addEventListener("click", () => {
        room = "";
        composer.hidden = true;
        render();
        opts.onSheet?.(false);
      });
    }
    await renderFeed(guard);
  }

  async function renderFeed(guard: () => boolean = () => tab === "chats" && !!room): Promise<boolean> {
    const peer = room;
    const feed = screen.querySelector<HTMLElement>("#feed");
    if (!feed || !peer) return false;
    let rows: Msg[];
    try {
      rows = await readArchive(peer);
    } catch (e) {
      if (!feedReady && guard()) {
        const why = e instanceof Denied ? "Компьютер не пускает этот телефон." : e instanceof Broke ? "Компьютер ответил ошибкой." : "Телефон не дозвонился до компьютера.";
        feed.innerHTML = `<div class="empty">Лента не прочиталась. ${esc(why)} Попробую сам.</div>`;
      }
      return false;
    }
    if (!guard() || peer !== room) return false;
    const html: string[] = [];
    let day = "";
    const windowish = isWindowRoom(peer);
    for (const m of rows) {
      const d = fmtDay(m.timestamp);
      if (d && d !== day) {
        html.push(`<div class="day">${esc(d)}</div>`);
        day = d;
      }
      const system = !!m.system || (windowish && !m.outgoing && m.sender_name === "Праксис");
      const name = m.outgoing ? agent : system ? "Праксис" : m.sender_name || "?";
      const showName = !m.outgoing && !system && !windowish && name !== state?.owner;
      const foreignRow = showName && !!state?.owner;
      const own = !m.outgoing && !system && !foreignRow && (windowish || !!state?.owner);
      const silence = system && m.kind === "silence";
      const cls = own ? "own" : system ? "system" + (silence ? " silence" : "") : m.outgoing ? "agent" : "";
      const topic = m.topic_title && !/__topic__/.test(peer) ? ` <span class="badge">${esc(m.topic_title)}</span>` : "";
      const head = m.outgoing
        ? `<span class="who-hand">${esc(agent)}</span><span>${fmtTime(m.timestamp)}</span>`
        : `${showName ? `<b>${esc(name)}</b>` : ""}${topic}<span>${fmtTime(m.timestamp)}</span>`;
      const media = mediaBlock(m)
        || (m.media ? ` <span class="muted">[${esc(m.media)}]</span>` : "");
      const mediaError = m.media_error ? `<p class="media-error">${esc(m.media_error)}</p>` : "";
      const text = artifactCaption(m.text || "", m.media_path);
      html.push(`<div class="msg ${cls}" data-at="${esc(m.timestamp || "")}"><div class="msg-head">${head}</div><div class="msg-body">${md(text)}${media}${mediaError}</div></div>`);
    }
    const next = html.join("");
    if (next === lastFeed && feedReady) return false;
    lastFeed = next;
    const nearBottom = screen.scrollHeight - screen.scrollTop - screen.clientHeight < 200;
    feed.innerHTML = next || `<div class="empty"><b>Здесь пока тихо</b>${windowish ? "Напиши первое сообщение внизу." : "Архива этой комнаты ещё нет."}</div>`;
    if (nearBottom || !feedReady) screen.scrollTop = screen.scrollHeight;
    feedReady = true;
    if (pendingJump) {
      const want = Date.parse(pendingJump);
      pendingJump = "";
      let best: HTMLElement | null = null;
      let gap = Infinity;
      for (const el of feed.querySelectorAll<HTMLElement>(".msg[data-at]")) {
        const t = Date.parse(el.dataset.at || "");
        const d2 = Math.abs(t - want);
        if (!isNaN(t) && d2 < gap) { gap = d2; best = el; }
      }
      if (best && gap <= 5 * 60_000) {
        best.scrollIntoView({ block: "center" });
        best.classList.add("flash");
        const hit = best;
        window.setTimeout(() => hit.classList.remove("flash"), 2400);
      }
    }
    return true;
  }

  // ---------------------------------------------------------------- композер (только в открытом чате)
  function syncComposer() {
    target.textContent = isWindowRoom(room) ? "" : `Ответ агента — в «${roomName}»`;
    say.placeholder = isWindowRoom(room) ? `Написать ${agent}…` : "Поручить агенту…";
    say.setAttribute("aria-label", isWindowRoom(room) ? `Сообщение ${agent}` : `Поручение агенту в чате «${roomName}»`);
  }
  say.addEventListener("input", () => {
    say.style.height = "auto";
    say.style.height = Math.min(say.scrollHeight, 140) + "px";
  });
  // -------------------------------------------------------------- картинка с телефона
  // Тот же контракт, что у окна (/api/say с `attachments`): камера или галерея —
  // одна кнопка. Снимок едет в зрение, документ — в рабочую папку хода.
  const attach = q<HTMLButtonElement>("#attach", root);
  const attachInput = q<HTMLInputElement>("#attach-input", root);
  const filesBox = q<HTMLElement>("#composer-files", root);
  const SHOT_MIME = ["image/png", "image/jpeg", "image/webp", "image/gif"];
  let shots: Array<{ name: string; mime: string; data: string; url: string; size: number }> = [];

  function clearShots() {
    for (const s of shots) URL.revokeObjectURL(s.url);
    shots = [];
    paintShots();
  }

  function paintShots() {
    filesBox.hidden = shots.length === 0;
    filesBox.innerHTML = shots
      .map((s, i) => `<span class="chip">${SHOT_MIME.includes(s.mime) ? `<img src="${s.url}" alt="">` : `<span>${esc(s.name)}</span>`}<button type="button" data-i="${i}" aria-label="Убрать">×</button></span>`)
      .join("");
    filesBox.querySelectorAll<HTMLButtonElement>("button[data-i]").forEach((b) => {
      b.addEventListener("click", () => {
        const [gone] = shots.splice(Number(b.dataset.i), 1);
        if (gone) URL.revokeObjectURL(gone.url);
        paintShots();
      });
    });
  }

  attach.setAttribute("aria-label", "Приложить файлы");
  attach.addEventListener("click", () => attachInput.click());
  attachInput.addEventListener("change", async () => {
    for (const f of Array.from(attachInput.files || [])) {
      if (f.size > 64 * 1024 * 1024) { toast("Файл больше 64 МБ."); continue; }
      if (shots.reduce((sum, s) => sum + s.size, 0) + f.size > 128 * 1024 * 1024) { toast("Вложения вместе больше 128 МБ."); continue; }
      if (shots.length >= 16) { toast("Не больше 16 файлов за раз."); break; }
      try {
        const data = await new Promise<string>((resolve, reject) => {
          const r = new FileReader();
          r.onerror = () => reject(r.error);
          r.onload = () => resolve(String(r.result || "").split(",", 2)[1] || "");
          r.readAsDataURL(f);
        });
        shots.push({ name: f.name || "файл", mime: f.type || "application/octet-stream", data, url: URL.createObjectURL(f), size: f.size });
      } catch {
        toast("Файл не прочитался.");
      }
    }
    attachInput.value = "";
    paintShots();
  });

  say.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      void doSend();
    }
  });
  send.addEventListener("click", () => void doSend());

  async function doSend() {
    const text = say.value.trim();
    const files = shots.slice();
    if ((!text && !files.length) || !room) return;
    send.disabled = true;
    try {
      const payload: Record<string, unknown> = { text };
      if (!isWindowRoom(room)) payload.chat = room;
      if (files.length) payload.attachments = files.map((s) => ({ name: s.name, mime: s.mime, data: s.data }));
      await post("/api/say", payload);
      say.value = "";
      say.style.height = "auto";
      if (files.length) clearShots();
      const unread = state?.runner?.ever === false;
      toast(
        !isWindowRoom(room)
          ? `Поручение передано агенту. Его ответ придёт в «${roomName}».`
          : unread
            ? "Легло в дерево: этот агент окно не читает"
            : "Ушло — агент прочитает в следующий ход",
      );
      setTimeout(() => bumpFeed(), 1200);
    } catch (e) {
      toast(
        e instanceof Denied
          ? "Не ушло: компьютер не пускает этот телефон. Текст остался в поле."
          : e instanceof Offline
            ? "Не ушло: нет связи с компьютером. Текст остался в поле."
            : "Не ушло: компьютер ответил ошибкой. Текст остался в поле.",
      );
    }
    send.disabled = false;
  }

  // ---------------------------------------------------------------- «Задачи»
  interface Agenda {
    active: Array<{ id?: string; kind?: string; goal?: string; target?: string; when?: string; recur?: string; status?: string }>;
    total: number;
  }
  interface ForgeTask {
    id: string;
    status?: string;
    priority?: string;
    goal?: string;
    agents?: Array<{ id: string; role?: string; status?: string; parent_unit_id?: string;
      custody?: "result" | "unknown" | "unresolved_stop"; ancestry_unknown?: boolean }>;
  }

  interface OwnerTelegramState { available: boolean; enabled?: boolean; state?: string; ok?: boolean }
  function ownerTelegramBody(value: OwnerTelegramState): string {
    const labels: Record<string, string> = { ready: "Работает", starting: "Запускается", off: "Выключен",
      error: "Ошибка сервиса", login_required: "Требуется вход", account_mismatch: "Другой аккаунт",
      offline: "Связь потеряна", unavailable: "Состояние недоступно" };
    const state = value.state || "unavailable";
    return `<div class="task-head"><b>Telegram Егора</b> <span class="muted" data-service-state aria-live="polite">${esc(labels[state] || labels.unavailable)}</span></div>` +
      `<div class="actions"><button type="button" class="chip" data-owner-telegram="${value.enabled ? "off" : "on"}" aria-pressed="${!!value.enabled}"${value.enabled === undefined ? " disabled" : ""}>${value.enabled ? "Выключить" : "Включить"}</button></div>`;
  }

  function paintOwnerTelegram(row: HTMLElement, state: OwnerTelegramState, force = false): void {
    const key = JSON.stringify([state.available, state.enabled, state.state]);
    if (!force && row.dataset.serviceView === key) return;
    row.dataset.serviceView = key;
    row.innerHTML = ownerTelegramBody(state);
    const hint=row.closest('details')?.querySelector('[data-hint="telegram"]');
    if(hint)hint.textContent=row.querySelector('[data-service-state]')?.textContent||'Подключение аккаунта';
  }

  let ownerTelegramRefreshRow: HTMLElement | null = null;
  let ownerTelegramRefreshAt = -Infinity;
  async function refreshOwnerTelegram(): Promise<void> {
    if (tab !== "system" || document.hidden) return;
    const row = screen.querySelector<HTMLElement>("[data-owner-telegram-row]");
    if (!row || row.hidden || row.hasAttribute("aria-busy") || ownerTelegramRefreshRow === row) return;
    if (performance.now() - ownerTelegramRefreshAt < 4000) return;
    const button = row.querySelector("button");
    ownerTelegramRefreshRow = row;
    ownerTelegramRefreshAt = performance.now();
    try {
      const state = await api<OwnerTelegramState>("/api/services/owner-telegram");
      if (row.isConnected && !row.hasAttribute("aria-busy") && row.querySelector("button") === button)
        paintOwnerTelegram(row, state);
    } catch {
      // The normal state tick retries when the page is online again.
    } finally {
      if (ownerTelegramRefreshRow === row) ownerTelegramRefreshRow = null;
    }
  }

  async function renderSystem(guard: () => boolean = () => tab === "system") {
    if(!guard())return;
    const revision=++systemEpoch;
    disposePraxisControl?.();disposePraxisControl=undefined;
    screen.innerHTML=systemLayout();
    paintTop();
    screen.querySelector<HTMLButtonElement>('[data-activity]')!.onclick=()=>showTab("now");
    const target=screen.querySelector<HTMLElement>('#praxis-control')!;
    const details=screen.querySelector<HTMLElement>('#system-details')!;
    const disposeControl=mountPraxisControl(target,settingsRequest);
    const disposeSpeech=mountSpeech(details,async<T>(path:string,body?:unknown,signal?:AbortSignal)=>{
      const response=await fetch(base+path,{
        method:body===undefined?'GET':'POST',cache:'no-store',credentials:'include',signal,
        headers:{...(key?{Authorization:'Bearer '+key}:{}),...(body===undefined?{}:{'Content-Type':'application/json'})},
        body:body===undefined?undefined:JSON.stringify(body)
      });
      // Paired devices have access to all speech routes. A Desk 403 means the
      // connection was denied, unlike a provider error inside a JSON reply.
      if(response.status===403){
        if(!signal?.aborted&&revision===systemEpoch&&details.isConnected)accessLost();
        throw new Error('unauthorized');
      }
      const result=await response.json();
      if(!response.ok)throw new Error(result.error||'unavailable');
      return result as T;
    });
    disposePraxisControl=()=>{disposeControl();disposeSpeech()};
    const [boxes, brain, models, ownerTelegram] = await Promise.all([
      scoped<{ available: boolean; why: string; containers: Array<{ name: string; up: boolean; status: string; image: string }> }>("/api/containers", "containers"),
      scoped<{ ok: boolean; note?: string; roles?: Record<string, Record<string, string>>; frameworks?: Record<string, unknown>; images?: Record<string, string | boolean>; image_models?: string[] }>("/api/brain", "brain"),
      scoped<{ ok: boolean; by_framework?: Record<string, { ok: boolean; models?: string[] }> }>("/api/brain-models", "brain"),
      scoped<OwnerTelegramState>("/api/services/owner-telegram", "owner-telegram"),
    ]);
    if (!guard()||revision!==systemEpoch||!details.isConnected) return;
    const ownerRow = screen.querySelector<HTMLElement>("[data-owner-telegram-row]")!;
    if (ownerTelegram?.available) {
      paintOwnerTelegram(ownerRow, ownerTelegram);
      ownerRow.hidden = false;
    }
    ownerRow.closest<HTMLDetailsElement>('details')!.hidden=ownerRow.hidden;
    const containers = (boxes?.available ? boxes.containers : []).filter(c => c.name !== "praxis-owner-telegram");
    const rows = containers
      .map(
        (c) => `<div class="task-row" data-box="${esc(c.name)}">
          <div class="task-head"><b>${esc(c.name)}</b> <span class="${c.up ? "muted" : "err"}">${esc(c.status)}</span></div>
          <div class="muted">${esc(c.image)}</div>
          <div class="actions">
            <button type="button" class="chip" data-restart-box="${esc(c.name)}">Перезапустить</button>
            <button type="button" class="chip" data-box-log="${esc(c.name)}">Журнал</button>
            <button type="button" class="chip" data-box-log="${esc(c.name)}" data-errors="1">Ошибки</button>
          </div>
        </div>`,
      )
      .join("");
    const live: string[] = [];
    for (const spec of Object.values(models?.by_framework || {})) if (spec.ok && spec.models) live.push(...spec.models);
    // 12.09: у роли четыре свои ручки (модель, фреймворк, запасная модель и её фреймворк)
    // плюс усилие — раньше отсюда менялась только основная модель, и запасная жила
    // лишь в llm.json руками. Шлём только то, что изменили.
    const frameworks = Object.keys(brain?.frameworks || {});
    const efforts = ["", "low", "medium", "high", "xhigh"];
    const opt = (values: string[], current: string) =>
      [...new Set([current, ...values])]
        .map((v) => `<option value="${esc(v)}"${v === current ? " selected" : ""}>${esc(v || "—")}</option>`)
        .join("");
    const field = (label: string, control: string) =>
      `<label style="display:flex;flex-direction:column;gap:2px;padding:4px 0"><span class="muted">${label}</span>${control}</label>`;
    const datalist = `<datalist id="brain-models">${[...new Set(live)].map((m) => `<option value="${esc(m)}"></option>`).join("")}</datalist>`;
    const brainRows = brain?.ok
      ? datalist + Object.entries(brain.roles || {}).filter(([role]) => role !== "evaluator" && role !== "memory")
          .map(([role, spec]) => {
            const f = (k: string) => String(spec[k] ?? "");
            const input = (k: string, placeholder = "") =>
              `<input list="brain-models" data-f="${k}" data-was="${esc(f(k))}" value="${esc(f(k))}" placeholder="${esc(placeholder)}" autocapitalize="off" autocorrect="off" spellcheck="false">`;
            const select = (k: string, values: string[]) =>
              `<select data-f="${k}" data-was="${esc(f(k))}">${opt(values, f(k))}</select>`;
            return `<div class="task-row" data-brain-form="${esc(role)}">
              <div class="task-head"><b>${esc(role)}</b> <span class="muted">${esc(f("framework"))} · ${esc(f("model"))}</span></div>
              ${field("Модель", input("model"))}
              ${field("Фреймворк", select("framework", frameworks))}
              ${field("Запасная модель", input("fallback_model", "пусто — без запасной"))}
              ${field("Фреймворк запасной", select("fallback_framework", ["", ...frameworks]))}
              ${field("Усилие", select("reasoning_effort", efforts))}
              <div class="actions"><button type="button" class="chip" data-brain-apply="${esc(role)}">Применить</button></div>
            </div>`;
          })
          .join("")
      : `<div class="empty">${esc(brain?.note || "мозг отсюда не читается")}</div>`;
    const imageConfig = brain?.images || { enabled: false, model: "gpt-image-2", quality: "auto", size: "auto", background: "opaque" };
    const imageValue = (key: string) => String(imageConfig[key] ?? "");
    const imageSelect = (key: string, choices: Array<[string, string]>) => `<select data-f="${key}" data-was="${esc(imageValue(key))}">${choices.map(([value, title]) => `<option value="${esc(value)}"${imageValue(key) === value ? " selected" : ""}>${esc(title)}</option>`).join("")}</select>`;
    const imageRows = brain?.ok ? `<div class="task-row" data-brain-form="images">
      <div class="task-head"><b>Изображения</b></div>
      <div class="muted">Генерация и правка через реле — доступна и когда основной голос работает на GLM.</div>
      ${field("Генерация", imageSelect("enabled", [["true", "Включена"], ["false", "Выключена"]]))}
      ${field("Модель", `<input data-f="model" data-was="${esc(imageValue("model"))}" value="${esc(imageValue("model"))}" list="image-models" autocapitalize="off" autocorrect="off" spellcheck="false"><datalist id="image-models">${(brain.image_models || ["gpt-image-2"]).map(model => `<option value="${esc(model)}"></option>`).join("")}</datalist>`)}
      ${field("Качество", imageSelect("quality", [["auto", "Автоматически"], ["low", "Черновик"], ["medium", "Среднее"], ["high", "Высокое"]]))}
      ${field("Размер", `<input data-f="size" data-was="${esc(imageValue("size"))}" value="${esc(imageValue("size"))}" placeholder="auto или 1024x1024" spellcheck="false">`)}
      ${field("Фон", imageSelect("background", [["opaque", "Обычный"], ["transparent", "Прозрачный"], ["auto", "Автоматически"]]))}
      <div class="actions"><button type="button" class="chip" data-brain-apply="images">Применить</button></div>
    </div>` : "";
    details.querySelector('[data-containers]')!.innerHTML=rows||(
      closed.has("containers")?notGiven("Контейнеры"):`<div class="empty">${esc(boxes?.why||"Список контейнеров недоступен")}</div>`);
    details.querySelector('[data-thinking]')!.innerHTML=brainRows;
    details.querySelector('[data-images]')!.innerHTML=imageRows||'<div class="empty">Настройки изображений недоступны</div>';
    details.querySelector('[data-hint="images"]')!.textContent=brain?.ok ? (imageConfig.enabled?imageValue('model'):'Генерация выключена'):'Нет данных';
    const current=brain?.roles?.main?.model||Object.values(brain?.roles||{})[0]?.model;
    if(current)details.querySelector('[data-hint="thinking"]')!.textContent=current;
  }

  async function renderTasks(guard: () => boolean = () => tab === "tasks") {
    screen.innerHTML = '<div class="empty">читаю…</div>';
    const [agenda, forge, board] = await Promise.all([
      scoped<Agenda>("/api/agenda", "agenda"),
      scoped<ForgeTask[]>("/api/forge", "forge"),
      scoped<{ board?: string }>("/api/board", "board"),
    ]);
    if (!guard()) return;
    if (!agenda && !forge && !board && (closed.has("agenda") || closed.has("forge") || closed.has("board"))) {
      screen.innerHTML = `<div class="screen-title">Задачи</div>` + notGiven("Задачи");
      return;
    }
    const agendaHTML = agenda
      ? `<div class="screen-title">Намеченное <span class="n">активных ${agenda.active.length} из ${agenda.total}</span></div>` +
        (agenda.active
          .slice(0, 40)
          .map(
            (t) => `<div class="task-row">
              <div class="task-head"><span class="badge">${esc(AGENDA_KIND[t.kind || ""] || t.kind || "?")}</span>${t.when ? ` <b class="mono">${esc(t.when)}</b>` : ""}${t.recur ? ` <span class="muted mono">повтор: ${esc(t.recur)}</span>` : ""}<span class="muted"> · ${esc(t.status || "")}</span></div>
              ${t.target ? `<div class="muted">→ ${esc(String(t.target))}</div>` : ""}
              <div class="task-goal">${esc((t.goal || "").slice(0, 220))}</div>
            </div>`,
          )
          .join("") || '<div class="empty">Пока ничего не намечено.</div>')
      : `<div class="screen-title">Намеченное</div><div class="empty">не прочиталось</div>`;
    const forgeHTML = forge
      ? `<div class="screen-title">Субагенты <span class="n">${forge.length}</span></div>` +
        (forge
          .map((t) => {
            const units = (t.agents || [])
              .map((a) => `<div class="task-unit">
                <span class="mono">${esc(a.id)}</span> <span class="badge">${esc(a.role || "исполнитель")}</span>
                <b class="${a.status === "error" || a.status === "failed" || a.status === "unknown" ? "err" : ""}">${esc(a.status === "unknown" ? "живость не подтверждена" : a.status || "неизвестно")}</b>
                ${a.custody === "unresolved_stop" ? '<div class="err">остановка не подтверждена</div>' : ""}
                ${a.parent_unit_id ? `<div class="muted">родитель ${esc(a.parent_unit_id)}</div>` : ""}
                ${a.ancestry_unknown ? '<div class="err">связь с родителем не подтверждена</div>' : ""}
              </div>`)
              .join("");
            return `<details class="fold"><summary><span class="dot"></span> <b>${esc(t.id)}</b> · ${esc(t.status === "done" ? "завершено" : t.status || "неизвестно")} · исполнителей: ${(t.agents || []).length} · по записи, живость не подтверждена</summary><div class="fold-body">${units || '<span class="muted">юнитов нет</span>'}</div></details>`;
          })
          .join("") || '<div class="empty">Субагентов сейчас нет.</div>')
      : `<div class="screen-title">Субагенты</div>${closed.has("forge") ? notGiven("Субагенты") : '<div class="empty">не прочиталось</div>'}`;
    const boardHTML = board ? `<div class="screen-title">Доска</div><div class="card md">${md(board.board || "Доска пуста.")}</div>` : "";
    screen.innerHTML = agendaHTML + forgeHTML + boardHTML;
  }

  // ---------------------------------------------------------------- «Пробуждения»
  async function renderWakes(guard: () => boolean = () => tab === "wakes") {
    screen.innerHTML = '<div class="empty">читаю…</div>';
    const got = await scoped<Run[]>("/api/runs?kind=wake&limit=40", "runs");
    if (!guard()) return;
    const next = state?.next_wake ? `<div class="now-idle"><span class="dot"></span><span>Следующее пробуждение: ${esc(fmtTime(state.next_wake) || state.next_wake)}</span></div>` : "";
    if (!got) {
      screen.innerHTML = `<div class="screen-title">Вейки</div>` + next + (closed.has("runs") ? notGiven("Пробуждения") : '<div class="empty">не прочиталось</div>');
      return;
    }
    screen.innerHTML =
      `<div class="screen-title">Пробуждения <span class="n">${got.length}</span></div>` +
      next +
      (got.map((r) => runRow(r)).join("") || '<div class="empty">Пробуждений ещё не было.</div>');
    bindRuns(screen, () => void renderWakes());
  }

  // ---------------------------------------------------------------- «Ещё»
  let sheetKind: "" | "more" | "settings" = "";
  let settingsRoot:HTMLElement|undefined;
  let dialogFocus:HTMLElement|null=null;
  let sheetEpoch=0,sheetCloseTimer:ReturnType<typeof setTimeout>|undefined;
  async function settingsRequest<T>(path:string,body?:unknown,signal?:AbortSignal):Promise<T> {
    const response=await call(path,body===undefined?{signal,cache:'no-store'}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),signal,cache:'no-store'});
    return response.json();
  }
  function openDialog(kind:'settings',title:string) {
    const opening=++sheetEpoch;clearTimeout(sheetCloseTimer);
    dialogFocus=document.activeElement instanceof HTMLElement?document.activeElement:null;
    forgeView?.pause();nowView?.stop();sheetKind=kind;sheet.classList.add('phone-dialog');
    sheet.setAttribute('role','dialog');sheet.setAttribute('aria-modal','true');sheet.setAttribute('aria-label',title);
    sheetHead.replaceChildren(el('span','',title));
    const close=el('button','phone-dialog-close','×') as HTMLButtonElement;close.type='button';close.setAttribute('aria-label','Закрыть '+title.toLowerCase());close.addEventListener('click',closeSheet);sheetHead.append(close);
    veil.hidden=false;sheet.hidden=false;requestAnimationFrame(()=>{if(opening!==sheetEpoch||sheetKind!==kind)return;veil.classList.add('show');sheet.classList.add('show');close.focus()});opts.onSheet?.(true);
  }
  function openSettings() {
    openDialog('settings','Настройки');
    if(!settingsRoot){settingsRoot=el('div');phoneSettings(settingsRoot,settingsRequest,(voice)=>{
      closeSheet();showTab("system");
      const section=screen.querySelector<HTMLDetailsElement>('#praxis-voice-group');
      if(voice&&section){section.open=true;section.scrollIntoView({block:"start"});}
    })}
    sheetBody.replaceChildren(settingsRoot);
  }
  function openSheet() {
    const opening=++sheetEpoch;clearTimeout(sheetCloseTimer);
    forgeView?.pause();nowView?.stop();sheet.classList.remove('phone-dialog');sheet.removeAttribute('aria-modal');sheet.removeAttribute('role');
    sheetKind = "more";
    veil.hidden = false;
    sheet.hidden = false;
    requestAnimationFrame(() => {
      if(opening!==sheetEpoch||sheetKind!=='more')return;
      veil.classList.add("show");
      sheet.classList.add("show");
    });
    drawMore();
    opts.onSheet?.(true);
  }
  function closeSheet() {
    if (!sheetKind) return;
    const closing=++sheetEpoch;clearTimeout(sheetCloseTimer);

    sheetKind = "";
    if(dialogFocus?.isConnected)dialogFocus.focus({preventScroll:true});dialogFocus=null;
    veil.classList.remove("show");
    sheet.classList.remove("show");
    sheetCloseTimer=setTimeout(() => {
      if (closing===sheetEpoch&&!sheetKind) {
        veil.hidden = true;
        sheet.hidden = true;
        sheet.classList.remove('phone-dialog');sheet.removeAttribute('aria-modal');sheet.removeAttribute('role');sheet.removeAttribute('aria-label');
        sheetBody.replaceChildren();
      }
    }, 220);
    opts.onSheet?.(false);
    if(tab==='now'&&running&&!document.hidden)nowView?.start();
    if(running&&!document.hidden)forgeView?.resume();
  }
  veil.addEventListener("click", () => { if(sheetKind==='more')closeSheet(); });
  root.addEventListener('keydown',event=>{
    if(event.key==='Escape'&&sheetKind){event.preventDefault();closeSheet();return}
    if(event.key==='Tab'&&sheetKind==='settings'){
      const items=[...sheet.querySelectorAll<HTMLElement>('button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),a[href],[tabindex="0"]')].filter(node=>node.getClientRects().length>0);
      const first=items[0],last=items.at(-1);
      if(event.shiftKey&&document.activeElement===first){event.preventDefault();last?.focus()}
      else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first?.focus()}
    }
  });
  window.addEventListener('helene:shell-update',event=>{
    if(sheetKind==='settings'&&settingsRoot?.dataset.dirty==='true'){
      event.preventDefault();toast('Доступна новая версия. Сначала сохрани правки настроек.');
    }
  });
  q("#btn-more", root).addEventListener("click", () => (sheetKind ? closeSheet() : openSheet()));
  let dragY = 0;
  sheet.addEventListener("touchstart", (e) => (dragY = e.touches[0].clientY), { passive: true });
  sheet.addEventListener("touchend", (e) => {
    if(sheetKind==='settings')return;
    if (e.changedTouches[0].clientY - dragY > 70 && sheetBody.scrollTop <= 0) closeSheet();
  });

  function drawMore() {
    sheetHead.innerHTML = `<span>Ещё</span>`;
    sheetBody.replaceChildren();
    const about = el("div", "more-row");
    about.append(el("h4", "", "Об этом телефоне"));
    const kind = opts.platform === "telegram" ? "мини-апп Telegram" : "приложение на экране «Домой»";
    about.append(el("p", "field-hint", `${agent} · ${kind} · ключ устройства ${key ? "есть" : "нет"} · канал ${base || location.host}. Облик меняется в настройках. Переписка, ходы и задачи читаются живьём с сервера Праксис; на телефоне ничего не хранится, кроме ключа.`));
    sheetBody.append(about);
    // Принудительное обновление руками — для iPhone, где WebView держит старую
    // сборку: та же сверка, что идёт сама при возврате на экран.
    const upd = el("div", "more-row");
    upd.append(el("h4", "", "Оболочка"));
    const updBtn = el("button", "btn btn-quiet", "Обновить оболочку");
    updBtn.type = "button";
    const updNote = el("p", "field-hint", `Сборка ${(document.querySelector<HTMLScriptElement>('script[type="module"][src*="assets/index-"]')?.getAttribute("src") || "").split("/").pop()?.replace(/^index-|\.js$/g, "") || "?"}. Обновляется сама при открытии и возврате на экран; кнопка — если не дождался сам.`);
    updBtn.addEventListener("click", async () => {
      updBtn.disabled = true;
      updNote.textContent = "Сверяю с сервером…";
      const went = window.heleneCheckShell ? await window.heleneCheckShell() : false;
      if (!went) {
        updNote.textContent = "Это уже свежая сборка.";
        updBtn.disabled = false;
      }
    });
    upd.append(updBtn, updNote);
    sheetBody.append(upd);
    const unpair = el("div", "more-row");
    unpair.append(el("h4", "", "Отвязать"));
    const b = el("button", "btn btn-danger", "Забыть ключ на этом телефоне");
    b.type = "button";
    b.addEventListener("click", () => {
      remember(opts.auth.storageKey, "");
      key = "";
      sendKey = true;
      closeSheet();
      accessLost();
    });
    unpair.append(b, el("p", "field-hint", "Праксис этот телефон помнит до отвязки в Настройках → Телефон; здесь только стирается ключ."));
    sheetBody.append(unpair);
  }

  // ---------------------------------------------------------------- опрос
  const FEED_MIN = 6000;
  const STATE_MIN = 8000;
  const STATE_MAX = 60000;
  const RUNS_MIN = 20000;
  const feedCeiling = () => (live ? 60000 : 30000);
  let feedDelay = FEED_MIN;
  let stateDelay = STATE_MIN;
  let feedTimer = 0;
  let stateTimer = 0;
  let runsTimer = 0;
  let feedBusy = false;
  let feedAgain = false;
  let stateBusy = false;

  function scheduleFeed() {
    clearTimeout(feedTimer);
    if (!running || document.hidden || !(tab === "chats" && room)) return;
    feedTimer = window.setTimeout(() => void tickFeed(), feedDelay);
  }
  function scheduleState() {
    clearTimeout(stateTimer);
    if (!running || document.hidden) return;
    stateTimer = window.setTimeout(() => void tickState(), stateDelay);
  }
  function scheduleRuns() {
    clearTimeout(runsTimer);
    if (!running || document.hidden) return;
    runsTimer = window.setTimeout(() => void tickRuns(), RUNS_MIN);
  }
  async function tickFeed() {
    if (feedBusy) {
      feedAgain = true;
      return;
    }
    feedBusy = true;
    let changed = false;
    try {
      changed = await renderFeed();
    } finally {
      feedBusy = false;
    }
    if (feedAgain) {
      feedAgain = false;
      feedDelay = FEED_MIN;
      void tickFeed();
      return;
    }
    feedDelay = changed ? FEED_MIN : Math.min(feedCeiling(), Math.round(feedDelay * 1.6));
    scheduleFeed();
  }
  async function tickState() {
    if (stateBusy) return;
    openLive();
    stateBusy = true;
    let st: Access;
    try {
      st = await renderState();
    } finally {
      stateBusy = false;
    }
    if (st === "denied") {
      accessLost();
      return;
    }
    if (st === "ok") void refreshOwnerTelegram();
    stateDelay = st === "ok" ? STATE_MIN : Math.min(STATE_MAX, Math.round(stateDelay * 1.6));
    scheduleState();
  }
  async function tickRuns() {
    // Без живых событий (канал их телефону не отдаёт) запуски перечитываются
    // сами — иначе «Сейчас» узнал бы о ходе только после перезагрузки.
    await loadRuns();
    paintTop();
    if (tab === "now") void renderNow();
    scheduleRuns();
  }
  function bumpFeed() {
    feedDelay = FEED_MIN;
    clearTimeout(feedTimer);
    if (running && !document.hidden && tab === "chats" && room) void tickFeed();
  }
  function bumpState() {
    stateDelay = STATE_MIN;
    clearTimeout(stateTimer);
    if (running && !document.hidden) void tickState();
  }

  let live: WebSocket | null = null;
  let liveTries = 0;
  function openLive() {
    if (live || !running || document.hidden || liveTries >= 1) return;
    liveTries += 1;
    try {
      const url = new URL(withKey("/tunnel"), location.href);
      url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
      live = new WebSocket(url.toString());
    } catch {
      live = null;
      return;
    }
    live.addEventListener("open", () => (liveTries = 0));
    const socket = live;
    live.addEventListener("message", (e) => {
      let ev: { t?: unknown; run_id?: unknown } = {};
      try {
        ev = JSON.parse(String(e.data)).event || {};
      } catch {
        return;
      }
      const kind = String(ev.t ?? "");
      if (kind === "run") {
        if (ev.run_id) evCache.delete(String(ev.run_id));
        void loadRuns().then(() => {
          void loadRooms();
          paintTop();
          if (tab === "now") {
            const card = screen.querySelector<HTMLElement>("#turn-live");
            if (card && card.dataset.run === liveRun()?.id) void refreshLive();
            else void renderNow();
          }
          else if (tab === "wakes") void renderWakes();
        });
        bumpFeed();
        bumpState();
      } else if (kind === "llm") {
        bumpState();
        if (tab === "now") {
          clearTimeout(liveTimer);
          liveTimer = window.setTimeout(() => void refreshLive(), 300);
        }
      } else if (kind === "health") {
        bumpState();
      }
    });
    live.addEventListener("close", () => {
      if (live !== socket) return;
      live = null;
      liveTries = 0;
      if (running && !document.hidden) window.setTimeout(openLive, 2000);
    });
  }
  function closeLive() {
    if (live) live.close();
    live = null;
  }

  // ---------------------------------------------------------------- доступ
  function showPair(title: string, text: string, action?: { label: string; onClick: () => void }) {
    pairBox.hidden = false;
    pairBox.innerHTML = `<h1>${esc(title)}</h1><p>${esc(text)}</p>`;
    if (action) {
      const b = el("button", "btn btn-primary", action.label);
      b.type = "button";
      b.addEventListener("click", action.onClick);
      pairBox.append(b);
    }
    if (opts.sign) pairBox.append(el("div", "pair-sign", opts.sign));
  }

  function accessLost() {
    disposePraxisControl?.();disposePraxisControl=undefined;
    if(tab==='system'){++systemEpoch;screen.replaceChildren()}
    forgeView?.close(); forgeView = undefined;
    nowView?.stop();
    running = false;
    clearTimeout(feedTimer);
    clearTimeout(stateTimer);
    clearTimeout(runsTimer);
    clearTimeout(liveTimer);
    closeLive();
    const s = opts.auth.pairScreen(key ? "closed" : "none");
    showPair(s.title, s.text, { label: key ? "Проверить снова" : "Попробовать снова", onClick: () => void (key ? recheck() : start()) });
  }

  async function recheck() {
    if ((await renderState()) !== "ok") return;
    enter();
  }

  function enter() {
    pairBox.hidden = true;
    running = true;
    if(tab==='system'&&!disposePraxisControl)showTab('system');
    liveTries = 0;
    openLive();
    stateDelay = STATE_MIN;
    scheduleState();
    scheduleRuns();
    void loadRuns().then(() => {
      paintTop();
      void loadRooms();
      if(tab==='now')showTab("now");
      else if(tab==='tasks' && !forgeView)showTab('tasks');
    });
  }

  async function start() {
    let pair: Redeem | null = null;
    // Updating or reopening an authorized PWA must not redeem its old QR
    // again. Keep enrollment for the initial connection/replacement only.
    if (key) {
      const current = await renderState();
      if (current === 'ok') { enter(); return; }
      if (current === 'offline') {
        const s=opts.auth.pairScreen('offline');
        showPair(s.title,s.text,{label:'Попробовать снова',onClick:()=>void start()});
        return;
      }
    }
    if (opts.auth.hasCredential()) {
      const got = await opts.auth.redeem();
      pair = got.result;
      if (pair === "ok" && got.key) {
        key = got.key;
        sendKey = true;
        if (got.agent) agent = got.agent;
        remember(opts.auth.storageKey, key);
      }
    }
    const access = await renderState();
    if (access === "ok") {
      enter();
      return;
    }
    if (access === "offline") {
      const s = opts.auth.pairScreen("offline");
      showPair(s.title, s.text, { label: "Попробовать снова", onClick: () => void start() });
      return;
    }
    if (pair && pair !== "ok") {
      const s = opts.auth.pairScreen(pair);
      showPair(s.title, s.text, s.retry ? { label: "Попробовать снова", onClick: () => void start() } : undefined);
      return;
    }
    if (key) {
      accessLost();
      return;
    }
    const s = opts.auth.pairScreen(null);
    showPair(s.title, s.text, { label: "Попробовать снова", onClick: () => void start() });
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      forgeView?.pause();
      nowView?.stop();
      clearTimeout(feedTimer);
      clearTimeout(stateTimer);
      clearTimeout(runsTimer);
      clearTimeout(liveTimer);
      closeLive();
      return;
    }
    if (!running) return;
    openLive();
    bumpState();
    void tickRuns();
    if (!sheetKind) forgeView?.resume();
    if (tab === "now") void renderNow();
    bumpFeed();
  });

  void start();

  return {
    closeSheet,
    sheetOpen: () => !!sheetKind,
    back: () => {
      if (sheetKind) {
        closeSheet();
        return true;
      }
      if (forgeView?.back()) return true;
      if (tab === "chats" && room) {
        room = "";
        composer.hidden = true;
        render();
        opts.onSheet?.(false);
        return true;
      }
      return false;
    },
  };
}
