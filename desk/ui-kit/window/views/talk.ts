import { t as uiText } from "../../../lang/lang";
import {stateActionLabel} from '../../status';
import { VoiceArrivals } from "../voice-arrivals";
import { voicePreferences } from "../voice-preferences";
const voiceArrivals = new VoiceArrivals();
// Чат: переписка комнаты в центре — слово агента текстом, как документ, слово
// владельца пузырём справа; ошибки хода на месте, человеческим словом и с
// действием. Ход агента — в панели справа (../panel).
//
// 28.09 (поток «окно»): лента — ключевой список (ui-kit/feed/keyed): каждое сообщение
// создаётся один раз и дальше правится на месте, новое вырастает плавно, прокрутку ведёт
// физика окна (../scroll). Раньше страница перерисовывалась `innerHTML` целиком на каждое
// событие хода — отсюда прыжки и «сообщение уходит вниз» (слово владельца 28.09). Плашки хода
// и ошибок стоят ВНИЗУ, у поля ввода: наверху 250 сообщений их никто не видел.
import { KeyedList } from "../../feed/keyed";
import { api, cfg, post } from "../api";
import { artifactCaption, mediaDescriptor, paperMediaHTML } from "../../paper-media";
import { deliveryWords, type FoldState } from "../../memory-fold";
import { replyPreview } from "../../reply-preview";
import { STARTERS } from "./learn";
import { bindFail, esc, failHTML, fmtDay, fmtTime, humanError, md, q } from "../lib";
import { isToday, systemNoticeText, hourRows } from "../../text";
import { hourHistory } from '../../hour-history';
import { currentId } from '../agents';
import * as panel from "../panel";
import * as turnActivity from "../turn-activity";
import { confirmedByFeed } from "../pending";
import { sameRoom } from "../session";
import * as scroll from "../scroll";
import { LEGACY_WINDOW_KEY, PRODUCT_NAME, S, WINDOW_ROOM, foreignHarness, isWindowRoom, type AgentState, type Pending, type Run } from "../state";

interface Msg {
  source_id?: string;
  source_message_id?: string;
  delivery_key?: string;
  timestamp?: string;
  outgoing?: boolean;
  text?: string;
  sender_name?: string;
  // Флаг харнесса: строка — служебная плашка ПРОДУКТА, а не слово агента
  // (localharness/transport.py, `row["system"] = True`). Из Telegram он прийти
  // не может: входящие строки собирает botapi из полей апдейта.
  system?: boolean;
  /** У служебной плашки: "silence" — молчание по решению / ход без реплики. */
  kind?: string;
  display_notice?: unknown;
  sender_id?: string | number;
  topic_title?: string;
  reply_to_message_id?: number;
  reply_to_sender_name?: string;
  reply_to_text?: string;
  reply_to_media?: string;
  media?: string;
  /** Вложение из дерева агента: путь ОТ ДЕРЕВА и вид (transport.archive). Голос
   *  агента приезжает так; строковый `media` остаётся подписью telegram-вложения. */
  media_path?: string;
  media_kind?: string;
  media_name?: string;
  media_size?: number;
  media_mime?: string;
  media_original_path?: string;
  media_error?: string;
  edited_at?: string;
}

/** Строка ленты: день или сообщение. `html` — и содержимое, и подпись «изменилось ли». */
type Row =
  | { kind: "day"; key: string; label: string }
  | { kind: "msg"; key: string; cls: string; at: string; html: string; own: string; messageId: string; source: string; run: string };

/** Узлы страницы чата — создаются один раз на страницу (комната сменилась — страница новая). */
interface Dom {
  page: HTMLElement;
  peer: string;
  zoom: HTMLElement;
  feed: KeyedList<Row>;
  pending: KeyedList<Pending>;
  empty: HTMLElement;
  notices: HTMLElement;
  painted: boolean;
  read?: object;
  noticesHTML: string;
  emptyHTML: string;
}

let refreshTimer = 0;
let root: HTMLElement | null = null;
const doms = new WeakMap<HTMLElement, Dom>();

function roomRuns(): Run[] {
  const key = S.room;
  return S.runs.filter((r) => {
    if (r.kind !== "chat_turn" || r.chat_id == null) return false;
    const k = String(r.chat_id);
    return k === key || (key === WINDOW_ROOM && k === LEGACY_WINDOW_KEY);
  });
}

/**
 * Exact conversation key. The server resolves product topic streams and the
 * legacy parent-row layout; filtering a bounded parent tail here loses topics.
 */
async function readArchive(peer: string): Promise<Msg[]> {
  const rows = await api<Msg[]>("/api/chat/" + encodeURIComponent(peer) + "?n=250" + (peer === "window" ? "&hours=1&fast=1&hour_limit=250" : ""));
  return peer === "window" ? hourRows(rows) : rows;
}

/** Ходы, которые не дошли до конца — на месте, под перепиской. */
const readFailures = new Set<string>();
try { for (const key of JSON.parse(localStorage.getItem("helene-read-failures") || "[]")) readFailures.add(String(key)); } catch { /* storage unavailable */ }
function waitingNotices(): string {
  return roomRuns().filter(r => r.status === "paused" && r.road_wait).map(r => {
    const wait = r.road_wait!;
    const date = new Date(wait.not_before);
    if (!Number.isFinite(date.getTime()) || !Number.isInteger(wait.attempt) || !Number.isInteger(wait.limit)) return "";
    const reason = wait.family === "empty_response" ? uiText("turn_activity.empty_response")
      : wait.family === "torn_stream" ? uiText("turn_activity.torn_stream")
      : /^http_[0-9]{3}$/.test(wait.family) ? "HTTP " + wait.family.slice(5) : uiText("turn_activity.connection");
    const text = uiText("turn_activity.retry", {reason, attempt: String(wait.attempt),
      limit: String(wait.limit), time: date.toLocaleString()});
    return '<div class="notice road-wait">' + esc(text) + '</div>';
  }).join("");
}
function failedNotices(): string {
  return waitingNotices() + terminalNotices();
}
function terminalNotices(): string {
  // Окно суток: иначе один сбой месячной давности висел красной плашкой при
  // каждом открытии Чата.
  const since = Date.now() - 24 * 3600 * 1000;
  const failed = roomRuns().filter((r) => {
    if (r.terminal_status !== "failed" && r.status !== "failed") return false;
    const at = new Date(r.created_at ?? "").getTime();
    return Number.isFinite(at) && at >= since && !readFailures.has(`${S.room}:${r.id}`);
  });
  if (!failed.length) return "";
  const last = failed[0];
  const day = fmtDay(last.created_at);
  const when = (isToday(last.created_at) ? "" : day + ", ") + fmtTime(last.created_at);
  const why = brainErrorIsCurrent() ? `: ${esc(S.agentState!.brain.last_error!)}` : "";
  return uiText("ui.ui.kit.window.views.talk.50ba795eb2", {p0: String(esc(when)), p1: String(why), p2: String(failed.length > 1 ? uiText("ui.ui.kit.window.views.talk.ce16ddd9c1", {p0: String(failed.length)}) : ""), p3: String(esc(failed.map(r => `${S.room}:${r.id}`).join('|'))), p4: String(esc(failed.map(r => `${S.room}:${r.id}`).join('|')))});
}

/**
 * Ошибка модели относится к тому, что сейчас в шапке, только если шапка про
 * модель: фраза про модель строится из той же короткой строки last_error.
 */
function brainErrorIsCurrent(): boolean {
  const s = S.agentState;
  return !!(s && s.brain && s.brain.last_error && s.phrase.includes(s.brain.last_error));
}

// Archive reads can finish between two owner polls. Reuse the window's decision
// about the current process and its actions, not the last raw reader heartbeat.
export interface StateNotice {
  level: 'error' | 'warn'; phrase: string; action?: AgentState['action']; detail?: string; fromReader?: boolean;
}
let stateNotice: StateNotice | null = null;
function brainNotice(): string {
  const s = stateNotice;
  if (!s) return "";
  const detail = s.fromReader && brainErrorIsCurrent() ? S.agentState!.brain.last_error_raw : s.detail;
  return `<div class="notice ${s.level === "error" ? "err" : ""}">
    <span class="dot ${s.level === "error" ? "failed" : ""}"></span>
    <span>${esc(s.phrase)}</span>
    ${s.action ? `<button class="notice-action" data-act="${esc(s.action.target)}" type="button">${esc(stateActionLabel(s.action))}</button>` : ""}
    ${detail ? uiText("ui.ui.kit.window.views.talk.06e379d3ed", {p0: String(esc(detail))}) : ""}
  </div>`;
}

/**
 * Cooperative stop requests do not restart the engine or undo completed effects.
 */
/** Последняя квитанция остановки хода — чтобы перерисовка не возвращала «Остановить ход»
 *  поверх записанной просьбы (ревью 25.09, A7 F8). */
let stopReceipt: { key: string; text: string; pending: boolean } | null = null;
let turnControls: HTMLElement | null = null;
let controlsBlocked = false;
let controlsStopSuppressed = false;

export function currentTurn(): { run_id: string; key: string } | null {
  const s = S.agentState;
  const r = s?.runner;
  if (!r?.alive || !r.busy || !r.run || r.run === "sleep") return null;
  if (s && "activity" in s) {
    const a = s.activity;
    if (!a || a.run_id !== r.run || a.kind !== "chat_turn"
        || !sameRoom(a.chat_id, S.room, WINDOW_ROOM, LEGACY_WINDOW_KEY)) return null;
  } else if (!roomRuns().some(run => run.id === r.run && run.status === "running")) return null;
  return { run_id: r.run, key: `${S.room}:${r.run}:${r.since}` };
}

export function interruptReceiptWords(receipt: Record<string, unknown> | null | undefined): string {
  if (!receipt || typeof receipt !== "object") return "";
  const n = (k: string) => Array.isArray(receipt[k]) ? (receipt[k] as unknown[]).length : 0;
  if (n("failed")) return uiText("ui.ui.kit.window.views.talk.a067789018");
  if (n("pending_tool_outcomes")) return uiText("ui.ui.kit.window.views.talk.0db1b79cd9");
  if (n("cancelled")) return uiText("ui.ui.kit.window.views.talk.42a576267d");
  if (!n("requested")) return uiText("ui.ui.kit.window.views.talk.56f5eb012b");
  return uiText("ui.ui.kit.window.views.talk.37bd566622");
}

export function mountTurnControls(container: HTMLElement) {
  turnControls = container;
  container.innerHTML = uiText("ui.ui.kit.window.views.talk.5f97a2c942");
  container.querySelector("button")!.addEventListener("click", () => void stopCurrentTurn());
}

export function onStateChange(blocked = false, stopSuppressed = false, notice = stateNotice) {
  stateNotice = notice;
  controlsBlocked = blocked;
  controlsStopSuppressed = stopSuppressed;
  const target = currentTurn();
  if (stopReceipt && stopReceipt.key !== target?.key) stopReceipt = null;
  if (turnControls) {
    const button = turnControls.querySelector<HTMLButtonElement>("button")!;
    button.hidden = blocked || !target || stopSuppressed;
    button.disabled = !!stopReceipt?.pending;
    button.textContent = stopReceipt?.pending ? uiText("ui.ui.kit.window.views.talk.8c37f21b90") : uiText("ui.ui.kit.window.views.talk.196eca5b0e");
    button.title = uiText("ui.ui.kit.window.views.talk.b9e06f602c");
    const receipt = turnControls.querySelector<HTMLElement>(".turn-receipt")!;
    receipt.textContent = !blocked && target ? stopReceipt?.text || "" : "";
  }
  if (root) {
    const dom = doms.get(root);
    if (dom) paintNotices(dom, stubNotice() + brainNotice() + failedNotices());
  }
}

async function stopCurrentTurn() {
  const target = currentTurn();
  if (!target || controlsBlocked || stopReceipt?.pending) return;
  const record = { key: target.key, text: uiText("ui.ui.kit.window.views.talk.f67d3fdc29"), pending: true };
  stopReceipt = record;
  onStateChange(controlsBlocked, controlsStopSuppressed);
  try {
    const answer = await post<{ ok: boolean; confirmed?: boolean; note?: string }>(`/api/run/${encodeURIComponent(target.run_id)}/cancel`, {});
    if (!answer.ok) throw new Error(answer.note || uiText("ui.ui.kit.window.views.talk.c0740b033b"));
    if (stopReceipt !== record) return;
    record.text = answer.note || (answer.confirmed ? uiText("ui.ui.kit.window.views.talk.42a576267d") : uiText("ui.ui.kit.window.views.talk.1a43bf64c4"));
    record.pending = false;
    onStateChange(controlsBlocked, controlsStopSuppressed);
  } catch (error) {
    if (stopReceipt !== record) return;
    record.text = humanError(error).text;
    record.pending = false;
    onStateChange(controlsBlocked, controlsStopSuppressed);
  }
}

function stubNotice(): string {
  const room = S.rooms.find((r) => r.key === S.room);
  if (!room?.stub) return "";
  return uiText("ui.ui.kit.window.views.talk.4791a364d4");
}

/**
 * Вложение строки ленты — проигрывателем или картинкой.
 *
 * Bytes use the authenticated artifact client; loading and playback are limited
 * to figures near the viewport. Saving keeps the original Telegram file.
 */
function mediaBlock(m: Msg): string {
  const rel = String(m.media_path || "").trim();
  if (!rel) return "";
  return paperMediaHTML(mediaDescriptor(m)!);
}

// ---------------------------------------------------------------- строки ленты

/** Строки ленты: дни и сообщения с устойчивыми ключами (время + кто + номер дубля). */
function buildRows(rows: Msg[], peer: string): Row[] {
  const originals = new Map(rows.filter(m => m.source_message_id).map(m => [String(m.source_message_id), m]));
  const windowish = isWindowRoom(peer);
  const out: Row[] = [];
  const seen = new Map<string, number>();
  let day = "";
  for (const m of rows) {
    const d = fmtDay(m.timestamp);
    if (d !== day) {
      out.push({ kind: "day", key: "day:" + (m.timestamp || "").slice(0, 10) + ":" + d, label: d });
      day = d;
    }
    // Плашка продукта — по ФЛАГУ харнесса, а не по имени отправителя: имя
    // входящего из Telegram выбирает сам отправитель. Вторая половина условия —
    // совместимость со старыми архивами без флага, и только в комнате окна.
    const system = !!m.system || (windowish && !m.outgoing && m.sender_name === PRODUCT_NAME);
    const name = m.outgoing ? S.agent : system ? PRODUCT_NAME : m.sender_name || String(m.sender_id ?? "");
    // Ярлык темы — только в общем архиве чата; внутри самой темы он лишний.
    const topic = m.topic_title && !/__topic__/.test(peer) ? ` <span class="badge quiet">${esc(m.topic_title)}</span>` : "";
    // Вложение из дерева агента: канал отдаёт его байтами (`/api/media`), и в
    // ленте оно перестаёт быть строкой с путём. Голос агента приезжает так.
    // Строковый `m.media` остаётся тем, чем был: подписью telegram-вложения.
    const media = mediaBlock(m) || (m.media ? ` <span class="muted">[${esc(m.media)}]</span>` : "") || (m.media_error ? `<p class="muted">${esc(m.media_error)}</p>` : '');
    const edited = m.edited_at ? uiText("ui.ui.kit.window.views.talk.1cf6b10ef7") : "";
    // Имя в подписи — только у чужих людей в общих комнатах.
    const showName = !m.outgoing && !system && !windowish && name !== S.agentState?.owner;
    // Справа — только владелец: чужая реплика из общей комнаты — слева, с именем.
    const foreign = showName && !!S.agentState?.owner;
    const own = !m.outgoing && !system && !foreign;
    // `kind: "silence"` — серая плашка (КОНТРАКТ A→B §3): молчание по
    // решению или ход без реплики; не слово агента и не тревога.
    const silence = system && (m.kind === "silence" || m.kind === "own_hour" || m.kind === "update");
    // Записка первого запуска (1.2.3): агенту она нужна целиком, человеку — нет. Серой
    // плашкой одной строкой, полный текст — по щелчку. Старые установки клали её без
    // `kind`: узнаём по началу текста.
    const birth = system && (m.kind === "birth" || (m.text || "").startsWith("Это твой первый запуск"));
    const cls = own ? "own" : system ? "system" + (silence || birth ? " silence" : "") : m.outgoing ? "agent" : "";
    const preview = replyPreview(m, originals);
    const reply = preview ? uiText("ui.ui.kit.window.views.talk.a65080ce17", {p0: String(esc(preview.id)), p1: String(esc(preview.author)), p2: String(esc(preview.text))}) : '';
    const head = m.outgoing
      ? `<span class="who-hand">${esc(S.agent)}</span><span>${fmtTime(m.timestamp)}${edited}</span>`
      : `${showName ? `<b>${esc(name)}</b>` : ""}${topic}<span>${fmtTime(m.timestamp)}${edited}</span>`;
    const visibleText = artifactCaption(m.text || "", m.media_path);
    const notice = systemNoticeText(m);
    const body = notice ? esc(notice).replace(/\n/g,"<br>") : birth
      ? uiText("ui.ui.kit.window.views.talk.d94296c171", {p0: String(md(m.text || ""))})
      : md(visibleText);
    const base = `${m.timestamp || ""}|${m.outgoing ? "a" : system ? "s" : "o"}|${m.sender_id ?? ""}`;
    const n = seen.get(base) ?? 0;
    seen.set(base, n + 1);
    out.push({
      kind: "msg",
      key: n ? `${base}#${n}` : base,
      cls,
      at: m.timestamp || "",
      messageId: String(m.source_message_id || ""),
      source: m.source_id || "",
      run: windowish && m.outgoing && !system
        ? /^telegram-outbox:(run-\d{8}T\d{6,}Z?-[0-9a-f]{8}):tool:/.exec(m.delivery_key || "")?.[1] || "" : "",
      html: `<div class="msg-head">${head}</div>${reply}<div class="msg-body">${body}${media}</div>`,
      own: own ? (m.text || "").trim() : "",
    });
  }
  return out;
}

function makeRow(r: Row): HTMLElement {
  const el = document.createElement("div");
  if (r.kind === "day") {
    el.className = "day";
    el.textContent = r.label;
  } else {
    el.className = `msg ${r.cls}`;
    el.dataset.at = r.at;
    el.dataset.messageId = r.messageId;
    el.dataset.source = r.source;
    el.dataset.replyRun = r.run;
    el.innerHTML = r.html;
  }
  return el;
}

function pendingEl(p: Pending): HTMLElement {
  const el = document.createElement("div");
  el.className = "msg own pending";
  el.dataset.pending = String(p.id);
  el.dataset.at = p.at;
  el.innerHTML = `<div class="msg-head"><span>${fmtTime(p.at)}</span></div>
      <div class="msg-body">${md(p.text)}</div>
      <div class="msg-note">${esc(p.note)}</div>`;
  return el;
}

function skeleton(page: HTMLElement, peer: string): Dom {
  page.addEventListener("click", event => {
    const link = (event.target as Element).closest<HTMLElement>("[data-reply-id]");
    if (!link) return;
    const target = Array.from(page.querySelectorAll<HTMLElement>(".msg[data-message-id]"))
      .find(row => row.dataset.messageId === link.dataset.replyId);
    if (target) { showMessage(target); return; }
    link.title = uiText("ui.ui.kit.window.views.talk.8d294b4319");
    let feedback = link.parentElement?.querySelector<HTMLElement>(".reply-feedback");
    if (!feedback) { feedback = document.createElement("p"); feedback.className = "receipt reply-feedback"; link.after(feedback); }
    feedback.textContent = link.title;
  });
  page.innerHTML = uiText("ui.ui.kit.window.views.talk.519701d003");
  const zoom = page.querySelector<HTMLElement>(".talk-zoom")!;
  const dom: Dom = {
    page,
    peer,
    zoom,
    feed: new KeyedList<Row>(page.querySelector<HTMLElement>(".feed")!, {
      key: (r) => r.key,
      create: makeRow,
      same: (a, b) => (a.kind === "day" ? b.kind === "day" && a.label === b.label : b.kind === "msg" && a.html === b.html && a.cls === b.cls && a.messageId === b.messageId && a.run === b.run && a.source === b.source),
      update(el, r) {
        if (r.kind === "day") { el.textContent = r.label; return; }
        el.className = `msg ${r.cls}`;
        el.innerHTML = r.html;
        el.dataset.messageId = r.messageId;
        el.dataset.source = r.source;
        el.dataset.replyRun = r.run;
        el.dataset.at = r.at;
      },
    }),
    pending: new KeyedList<Pending>(page.querySelector<HTMLElement>(".pending-box")!, {
      key: (p) => "p" + p.id,
      create: pendingEl,
      same: (a, b) => a.note === b.note && a.state === b.state,
      update(el, p) {
        const note = el.querySelector(".msg-note");
        if (note) note.textContent = p.note;
      },
    }),
    empty: page.querySelector<HTMLElement>(".talk-empty")!,
    notices: page.querySelector<HTMLElement>(".talk-notices")!,
    painted: false,
    noticesHTML: "",
    emptyHTML: "",
  };
  doms.set(page, dom);
  return dom;
}

// ---------------------------------------------------------------- отрисовка

/** Перерисовать только пузыри отправляемого, не трогая ленту. */
export function paintPending() {
  dispatchEvent(new Event("frame-pending"));
  if (!root || S.view !== "talk") return;
  const dom = doms.get(root);
  if (!dom) return;
  scroll.preserve(() => dom.pending.set(S.pending.filter((p) => p.room === S.room), { animate: true }));
  paintEmpty(dom, dom.feed.size > 0);
  if (root.closest(".claude-layout")) turnActivity.sync(root);
}

function paintEmpty(dom: Dom, hasRows: boolean) {
  const pend = S.pending.some((p) => p.room === S.room);
  const show = !hasRows && !pend;
  dom.empty.hidden = !show;
  if (!show) return;
  const windowish = isWindowRoom(dom.peer);
  const emptyText = windowish ? uiText("ui.ui.kit.window.views.talk.38455fc008") : uiText("ui.ui.kit.window.views.talk.4b71346fa2");
  // Четыре начала — только в пустой переписке с агентом этого окна, и только
  // пока она пуста: с первым же сообщением полоска уходит навсегда. Тому, кто
  // уже написал, подсказки «с чего начать» не нужны, а место они занимают ровно
  // там, где идёт разговор.
  const starters = windowish
    ? `<div class="starters">${STARTERS.map((st, i) =>
        `<button class="starter" type="button" data-starter="${i}">${esc(st.label)}</button>`).join("")}</div>`
    : "";
  const html = uiText("ui.ui.kit.window.views.talk.6668513c39", {p0: String(emptyText), p1: String(starters)});
  if (html === dom.emptyHTML) return;
  dom.emptyHTML = html;
  dom.empty.innerHTML = html;
  for (const b of dom.empty.querySelectorAll<HTMLButtonElement>("[data-starter]")) {
    b.addEventListener("click", () => {
      const st = STARTERS[Number(b.dataset.starter)];
      if (st) dispatchEvent(new CustomEvent("frame-template", { detail: st.template }));
    });
  }
}

/** Плашки внизу ленты: переписываются, только если слова изменились, и не посреди «прервать?». */
function paintNotices(dom: Dom, html: string) {
  if (html === dom.noticesHTML) return;
  dom.noticesHTML = html;
  scroll.preserve(() => { dom.notices.innerHTML = html; });
  for (const b of dom.notices.querySelectorAll<HTMLButtonElement>("[data-go]")) {
    b.addEventListener("click", () => dispatchEvent(new CustomEvent("frame-go", { detail: b.dataset.go })));
  }
  // ⚠ ЖИВОЙ СЛУЧАЙ 17.09. Кнопка плашки состояния несёт ЦЕЛЬ ДЕЙСТВИЯ, а не имя раздела:
  // харнесс присылает `settings` или `restart`. Она стояла среди `[data-go]`, и «Перезапустить»
  // в переписке открывало раздел «restart», которого нет: вместо перезапуска агента —
  // пустой экран с «Не получилось» и `reading 'render'` в подробностях. Кнопка состояния
  // в шапке разбирала те же цели правильно — расходились ровно здесь.
  for (const b of dom.notices.querySelectorAll<HTMLButtonElement>("[data-act]")) {
    b.addEventListener("click", () => {
      if (b.dataset.act === "restart") dispatchEvent(new Event("frame-restart"));
      else dispatchEvent(new CustomEvent("frame-go", { detail: b.dataset.act }));
    });
  }
  for (const b of dom.notices.querySelectorAll<HTMLButtonElement>("[data-read-failures]")) {
    b.addEventListener("click", () => {
      for (const key of (b.dataset.readFailures || "").split('|')) if (key) readFailures.add(key);
      while (readFailures.size > 500) readFailures.delete(readFailures.values().next().value!);
      try { localStorage.setItem("helene-read-failures", JSON.stringify([...readFailures])); } catch { /* in-memory acknowledgement stays */ }
      if (root) void render(root);
    });
  }
  for (const b of dom.notices.querySelectorAll("[data-live-runs]")) b.addEventListener("click", () => dispatchEvent(new Event("frame-live-runs")));
  bindFail(dom.notices, () => { if (root) void render(root); });

}

// Store only viewport geometry, scoped by installation and room. Reopen through
// the scroller before the first painted frame, including after a window reload.
let savePosition: (() => void) | undefined;
export function leaveRoom() {
  savePosition?.();
  savePosition = undefined;
}
function restorePosition(dom: Dom, inline: boolean) {
  const sc = scroll.view();
  if (!sc) return;
  if (!inline) { sc.toBottom(false); return; }
  const key = "helene.position." + JSON.stringify([cfg.base, cfg.agent, S.agent, dom.peer]);
  let top = NaN;
  try { top = Number(localStorage.getItem(key) ?? NaN); } catch { /* private window */ }
  if (Number.isFinite(top) && top >= 0) sc.scrollTo(top, false);
  else sc.toBottom(false);
  let timer = 0;
  const save = () => {
    if (!dom.page.isConnected || S.view !== "talk" || !dom.painted) return;
    try {
      if (sc.el.scrollHeight - sc.el.clientHeight - sc.el.scrollTop < 5) localStorage.removeItem(key);
      else localStorage.setItem(key, String(Math.max(0, sc.el.scrollTop)));
    } catch { /* optional storage */ }
  };
  const changed = () => { clearTimeout(timer); timer = window.setTimeout(save, 180); };
  sc.el.addEventListener("scroll", changed, { passive: true });
  window.addEventListener("pagehide", save);
  savePosition = () => {
    clearTimeout(timer);
    sc.el.removeEventListener("scroll", changed);
    window.removeEventListener("pagehide", save);
    save();
  };
}

export async function render(container: HTMLElement): Promise<void> {
  root = container;
  const title = q<HTMLElement>("#head-title");
  title.textContent = S.roomName;
  // Над своей комнатой агент подписан своим почерком; чужие комнаты — нет.
  title.classList.toggle("hand", S.room === WINDOW_ROOM);
  dispatchEvent(new CustomEvent("frame-room", {detail: {scope: S.agent+'|'+S.room}}));
  const peer = S.room;
  let dom = doms.get(container);
  if (!dom || dom.peer !== peer) dom = skeleton(container, peer);
  const inlineActivity = !!container.closest(".claude-layout");
  if (dom.painted && inlineActivity && !savePosition && S.view === "talk") restorePosition(dom, true);
  if (inlineActivity) turnActivity.sync(container);
  if (S.view === "talk") scroll.sectionShown(true, dom.zoom);
  // Сорванное чтение и пустая комната давали ОДИН результат [] — и обрыв связи
  // стирал всю переписку. Теперь пусто — только после успешного ответа, а при обрыве
  // лента остаётся той, что была (её узлы никуда не деваются).
  const ticket = dom.read = {};
  const current = () => doms.get(container) === dom && dom.read === ticket && S.room === peer;
  let rows: Msg[];
  try {
    rows = await readArchive(peer);
  } catch (e) {
    if (!current()) return;
    if (!dom.painted) {
      dom.empty.hidden = false;
      dom.emptyHTML = "";
      dom.empty.innerHTML = failHTML(e);
      bindFail(dom.empty, () => void render(container));
      return;
    }
    paintNotices(dom, uiText("ui.ui.kit.window.views.talk.bcc1960376", {p0: String(esc(humanError(e).text))}));
    return;
  }
  if (!current()) return; // комната сменилась, пока читали
  // Подтверждённые лентой пузыри «отправляется…» снимаем — и их строки ленты встают
  // на место пузыря без роста: подмена одного на другое не должна мигать.
  const freshVoice = voiceArrivals.observe(S.agent+'|'+peer,rows.filter(m=>mediaDescriptor(m)?.kind==='audio').map(m=>({key:String(m.media_path),at:m.timestamp||''})),voicePreferences().autoplay);
  for(const m of rows) {
    const foreign=!isWindowRoom(peer) && !!S.agentState?.owner && m.sender_name!==S.agentState.owner;
    if(!m.system && (m.outgoing || foreign) && freshVoice.has(String(m.media_path)))dispatchEvent(new CustomEvent('helene:voice-incoming',{detail:mediaDescriptor(m)}));
  }
  const own = rows.filter((m) => !m.outgoing && !m.system);
  const confirmed = new Set<string>();
  if (S.pending.length) {
    // Голосовое и картинка лентой несут не заглушку пузыря, а «[голосовое]: расшифровка»
    // — правило сверки в ui-kit/window/pending.ts (26.09, пузыри висели до перезапуска).
    S.pending = S.pending.filter((p) => {
      if (p.room !== peer || !confirmedByFeed(p, own)) return true;
      confirmed.add(p.text.trim());
      return false;
    });
  }
  dispatchEvent(new Event("frame-pending"));
  const list = buildRows(rows, peer);
  const d = dom;
  const firstPaint = !d.painted;
  scroll.preserve(() => {
    const history = d.zoom.querySelector<HTMLDetailsElement>('.hour-history');
    if (peer === WINDOW_ROOM && !foreignHarness()) {
      if (!history) d.zoom.querySelector('.feed')!.before(hourHistory(api, () => JSON.stringify([cfg.base,cfg.agent,cfg.key,currentId(),S.room])));
    } else history?.remove();
    d.feed.set(list, {
      animate: d.painted,
      still: (el) => confirmed.size > 0 && el.classList.contains("own") && confirmed.has((el.querySelector(".msg-body")?.textContent || "").trim()),
    });
    d.pending.set(S.pending.filter((p) => p.room === peer), { animate: d.painted });
  });
  d.painted = true;
  paintEmpty(d, list.length > 0);
  paintNotices(d, stubNotice() + brainNotice() + failedNotices());
  // История пришла после начального homeScroll на пустой странице. Ставим
  // низ до первого кадра с сообщениями; последующие обновления следуют плавно.
  if (inlineActivity) turnActivity.sync(container);
  if (firstPaint && S.view === "talk" && container.isConnected) restorePosition(dom, inlineActivity);
  void paintFold(container, peer);
  // Прокрутку ведёт каркас (`homeScroll`) и физика окна: прилипшая лента сама едет к новому.
  if (!inlineActivity) await panel.render();
}

// Memory is authored by the acting agent. The chat has no hot counter or force
// control; keep only transport delivery status (not a compaction report).
async function paintFold(container: HTMLElement, room: string): Promise<void> {
  const box = container.querySelector<HTMLElement>("[data-fold-box]");
  if (!box) return;
  try {
    const st = await api<FoldState>(`/api/memory-fold/${encodeURIComponent(room)}`);
    if (!box.isConnected || S.room !== room) return;
    const delivery = deliveryWords(st);
    box.innerHTML = delivery ? `<div class="notice"><span>${esc(delivery)}</span></div>` : "";
  } catch {
    // A failed optional delivery-status read must not invent memory state.
    if (box.isConnected && S.room === room) box.replaceChildren();
  }
}

// ---------------------------------------------------------------- живое

/** Archive intake is independent of model activity and runner pause. */
export function onArchiveEvent() {
  if (S.view !== "talk" || !root || !root.isConnected) return;
  clearTimeout(refreshTimer);
  refreshTimer = window.setTimeout(() => {
    if (root && root.isConnected && S.view === "talk") void render(root);
  }, 700);
}

export function onRunEvent(runId: string) {
  if (root?.closest(".claude-layout")) turnActivity.schedule();
  else panel.onRunEvent(runId);
  if (S.view !== "talk" || !root) return;
  clearTimeout(refreshTimer);
  refreshTimer = window.setTimeout(() => {
    // За эти 700 мс владелец успевает уйти на «Файлы» — проверяем раздел снова.
    if (root && S.view === "talk") void render(root);
  }, 700);
}

export function afterSend() {
  clearTimeout(refreshTimer);
  // Своё отправленное — всегда к низу: ответ придёт туда.
  scroll.view()?.toBottom(true);
  refreshTimer = window.setTimeout(() => {
    if (root && S.view === "talk") void render(root);
  }, 1500);
}

/** Показать в ленте сообщение, ближайшее к моменту `at` (ISO): ссылка «Открыть в чате» с карточки хода. */
export function jumpTo(at: string): boolean {
  if (!root || !at) return false;
  const want = Date.parse(at);
  if (isNaN(want)) return false;
  let best: HTMLElement | null = null;
  let gap = Infinity;
  for (const el of root.querySelectorAll<HTMLElement>(".msg[data-at]")) {
    const t = Date.parse(el.dataset.at || "");
    if (isNaN(t)) continue;
    const d = Math.abs(t - want);
    if (d < gap) { gap = d; best = el; }
  }
  if (!best || gap > 5 * 60_000) return false;
  showMessage(best);
  return true;
}

function showMessage(best: HTMLElement): void {
  const sc = scroll.view();
  if (sc) {
    const r = best.getBoundingClientRect();
    const v = sc.el.getBoundingClientRect();
    sc.scrollTo(sc.el.scrollTop + r.top - v.top - (v.height - r.height) / 2);
  } else best.scrollIntoView({ block: "center" });
  best.classList.add("flash");
  window.setTimeout(() => best?.classList.remove("flash"), 2400);
}
