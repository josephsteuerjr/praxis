import { t as uiText, locale } from "../../lang/lang";
// Колонка ходов справа от переписки — переделана целиком 28.09 (слово владельца: «правая
// вкладка как была ублюдской неразличимой и с неудобно разворачиваемыми шагами… там
// вообще всё надо менять»).
//
// Что изменилось:
//  - ходы — лентой со временем и точкой состояния: крупно, что агент сделал/сказал;
//    мельче — на что («владелец: …»); строкой — шаги, руки, время, кэш. Различимо с первого
//    взгляда, без раскрытия;
//  - раскрытие — на месте и плавно (высота растёт), без перерисовки всей колонки:
//    раньше щелчок по ходу пересобирал колонку `innerHTML` целиком;
//  - шаги внутри — строками со значками (мысль, компьютер, файл, поиск, ответ, итог);
//    каждая рука раскрывается до параметров и результата;
//  - идущий ход — сверху, шаги появляются по одному и вырастают, а не перерисовываются.
// Всё — ключевыми списками (ui-kit/feed/keyed): узлы создаются один раз и правятся.
import { KeyedList } from "../feed/keyed";
import { slide } from "../feed/disclosure";
import type { Scroller } from "../feed/scroller";
import { api, cfg } from "./api";
import { resetRunHTML, bindRunReset } from './runlist';
import { workActivity, observeActivity } from './work-activity';
import './styles/work-activity.css';
import { bindFail, esc, failHTML, fmtDur, fmtTime, q } from "./lib";
import { fmtK, runOriginText } from "../text";
import { renderSteps, ACTIONS, clip, frameStripHTML, lastUsage, toolSummary, toolTraceHTML, terminalLabel, textBox, modelProgressLabel, modelPreviewHTML, type RunDetail } from "../steps";
export { stepsHTML, type RunDetail } from "../steps";
import * as scroll from "./scroll";
import { forgePanel } from './views/forge-panel';
import './views/forge-panel.css';
import { LEGACY_WINDOW_KEY, S, WINDOW_ROOM, foreignHarness, runIsRecent, type Run } from "./state";

interface Turn {
  run_id: string;
  kind?: string;
  who?: string;
  in?: string;
  out?: string;
  ts?: string | number;
  delivery?: string;
  held?: string;
  note?: string;
}

type Status = "live" | "done" | "failed" | "silent" | "attention";

interface TurnRow {
  id: string;
  status: Status;
  at: string; // ISO — время хода
  title: string;
  cause: string;
  live: boolean;
}

const EV_KIND: Record<string, string> = {
  get chat_turn() { return uiText("ui.ui.kit.window.panel.8eb484df7b"); },
  get wake() { return uiText("ui.ui.kit.window.panel.0f3c3b6b95"); },
  get task_window() { return uiText("ui.ui.kit.window.panel.5943c4045e"); },
  get moderation() { return uiText("ui.ui.kit.window.panel.5cb789e9aa"); },
};

// ---------------------------------------------------------------- значки (линия, как облик)

const ICON: Record<string, string> = {
  think: '<path d="M8 13.5c-2.4-.6-4-2.5-4-4.8C4 6 6.2 4 9 4c.6-1.2 2-2 3.5-2C15 2 17 4 17 6.3c1.2.5 2 1.7 2 3 0 1.9-1.6 3.4-3.6 3.4H12l-3 3v-2.2z"/>',
  computer: '<rect x="3" y="4" width="14" height="10" rx="1.5"/><path d="M7.5 17h5M10 14v3"/>',
  shell: '<rect x="3" y="4" width="14" height="12" rx="1.5"/><path d="m6.5 8.5 2.2 1.8-2.2 1.8M10.5 12.5h3"/>',
  file: '<path d="M5.5 3.5h6l3 3v10h-9z"/><path d="M11.5 3.5v3h3"/>',
  edit: '<path d="M4 16l1-4 8.5-8.5 3 3L8 15z"/><path d="M11.5 5.5l3 3"/>',
  search: '<circle cx="9" cy="9" r="4.5"/><path d="m12.5 12.5 4 4"/>',
  web: '<circle cx="10" cy="10" r="6.5"/><path d="M3.5 10h13M10 3.5c2 2 2 11 0 13M10 3.5c-2 2-2 11 0 13"/>',
  memory: '<path d="M6 3.5h8v13l-4-3-4 3z"/>',
  reply: '<path d="M4 4.5h12v8H9l-3.5 3v-3H4z"/>',
  end: '<path d="m5 10.5 3.2 3L15 6.5"/>',
  fail: '<path d="m6 6 8 8M14 6l-8 8"/>',
  hand: '<circle cx="10" cy="10" r="2.6"/><path d="M10 3v2.2M10 14.8V17M3 10h2.2M14.8 10H17M5 5l1.6 1.6M13.4 13.4 15 15M5 15l1.6-1.6M13.4 6.6 15 5"/>',
  origin: '<path d="M4 10h9M10 6l4 4-4 4"/>',
  word: '<path d="M5 6h10M5 10h10M5 14h6"/>',
};
function icon(kind: string): string {
  return `<svg class="ico" viewBox="0 0 20 20" aria-hidden="true">${ICON[kind] || ICON.hand}</svg>`;
}
// ---------------------------------------------------------------- подписи

/** Скобки кадра (`[thread #898 …]`) и подпись «Имя: » — адрес, а не слова. */
const clean = (s: string) =>
  s
    .replace(/^\s*…?\s*\[[^\]]{0,200}\]\s*/, "")
    .replace(/^[^:\n]{1,40}:\s*/, "")
    .replace(/[*_`#>]+/g, "")
    .replace(/\s+/g, " ")
    .trim();

function noteWords(note: string): string {
  const n = String(note || "").trim();
  const m = n.match(/^(done|wait|blocked|silence)\s*:\s*(.*)$/i);
  const body = m ? m[2] : n;
  const head = m ? (m[1].toLowerCase() === "wait" ? uiText("ui.ui.kit.window.panel.eb451ec6a0") : m[1].toLowerCase() === "blocked" ? uiText("ui.ui.kit.window.panel.82a25559f5") : "") : "";
  return body.trim() ? head + clean(body) : "";
}

function turnAt(t: Turn, run?: Run): string {
  if (run?.created_at) return run.created_at;
  const s = parseFloat(String(t.ts ?? ""));
  return Number.isFinite(s) ? new Date(s * 1000).toISOString() : "";
}

function rowOf(t: Turn, run: Run | undefined, liveId: string): TurnRow {
  const out = clean(t.out || "");
  const inn = clean(t.in || "");
  const note = noteWords(t.note || "");
  const who = (t.who || "").trim();
  const live = t.run_id === liveId;
  const failed = run?.terminal_status === "failed" || run?.status === "failed" || t.delivery === "failed";
  const uncertain=run?.status==='in_doubt' || t.delivery==='unknown';
  const status: Status = live ? "live" : uncertain ? "attention" : failed ? "failed" : t.held === "unspoken" ? "silent" : "done";
  const title = out || note || (t.held === "unspoken" ? uiText("ui.ui.kit.window.panel.13f655a697") : "") || `${EV_KIND[run?.kind || t.kind || ""] || uiText("ui.ui.kit.window.panel.8eb484df7b")} · ${fmtTime(turnAt(t, run))}`;
  const cause = inn ? `${who || uiText("ui.ui.kit.window.panel.bdde6ebee2")}: «${clip(inn, 140)}»` : who ? `${EV_KIND[run?.kind || t.kind || ""] || uiText("ui.ui.kit.window.panel.8eb484df7b")} · ${who}` : "";
  return { id: t.run_id, status, at: turnAt(t, run), title: clip(title, 220), cause, live };
}

/** Строка «3 шага · компьютер ×2 · 24 с · кэш 97%» — из подробностей хода. */
function metaOf(d: RunDetail | undefined): string {
  if (!d) return "";
  const its = d.iterations || [];
  const tools = new Map<string, number>();
  let ms = 0;
  for (const it of its) {
    ms += it.ms || 0;
    for (const t of it.tools || []) {
      if (["reply", "end_turn", "telegram.deliver"].includes(t.tool || "")) continue;
      const name = (ACTIONS[t.tool || ""] || t.tool || uiText("ui.ui.kit.window.panel.d7121c802d")).toLowerCase();
      tools.set(name, (tools.get(name) || 0) + 1);
    }
  }
  const parts: string[] = [];
  if (its.length) parts.push(`${its.length} ${plural(its.length, uiText("ui.ui.kit.window.panel.7b5a510cc0"), uiText("ui.ui.kit.window.panel.4fa5f41732"), uiText("ui.ui.kit.window.panel.45bca79036"))}`);
  const top = [...tools.entries()].sort((a, b) => b[1] - a[1]).slice(0, 2);
  for (const [name, n] of top) parts.push(n > 1 ? `${name} ×${n}` : name);
  if (ms) parts.push(fmtDur(ms / 1000));
  const u = lastUsage(d);
  if (u && u.in + u.cached) parts.push(uiText("ui.ui.kit.window.panel.4f55e8449c", {p0: String(Math.round((100 * u.cached) / (u.in + u.cached)))}));
  return parts.join(" · ");
}

function plural(n: number, one: string, few: string, many: string): string {
  const form = new Intl.PluralRules(locale()).select(n);
  return form === "one" ? one : form === "few" ? few : many;
}

// ---------------------------------------------------------------- шаги хода

interface StepRow { key: string; html: string; cls: string }

/** Шаги хода строками: повод, мысль и руки каждой итерации, слово, итог. */
function stepRows(d: RunDetail, withFrame = true): StepRow[] {
  const rows: StepRow[] = [];
  const runId = d.id || "";
  if(d.manifest?.status==='in_doubt')rows.push({key:'uncertainty',cls:'st st-uncertainty is-attention',
    html:esc(uiText('run.outcome.evidence_needed'))});
  const live = d.manifest?.status === "running";
  const claude = globalThis.document?.querySelector("#app")?.classList.contains("claude-layout") === true;
  const origin = clean(runOriginText(d.origin));
  if (origin && !claude) {
    rows.push({ key: "origin", cls: "st st-origin", html:
      uiText("ui.ui.kit.window.panel.f756532d1f", {p0: String(icon("origin")), p1: String(esc(clip(origin, 300)))}) +
      openLink(d) });
  }
  (d.iterations || []).forEach((it, i) => {
    const key = it.call_id || String(it.seq ?? i + 1);
    const u = it.usage || {};
    const cached = u.cache_read || 0;
    const total = (u.in || 0) + cached;
    const complete = it.status === "completed" || (it.status !== "failed" && it.ms != null);
    const thinking = !complete && it.status !== "failed" && !it.tools?.length && live;
    const cut = complete && it.stop === "max_tokens";
    const meta = [it.ms != null ? uiText("ui.ui.kit.window.panel.baf1ec7874", {p0: (it.ms / 1000).toLocaleString(locale(), {minimumFractionDigits: 1, maximumFractionDigits: 1})}) : "", u.in != null ? `${fmtK(total)} → ${fmtK(u.out || 0)}` : ""].filter(Boolean).join(" · ");
    const state = it.status === "failed" ? uiText("ui.ui.kit.window.panel.286475bfb9") : cut ? uiText("ui.ui.kit.window.panel.515f508429") : thinking && !it.preview?.thinking ? uiText("ui.ui.kit.window.panel.c3f9707361") : "";
    if(thinking || it.status === "failed" || cut) rows.push({ key: "it:" + key, cls: `st st-think${thinking ? " is-live" : ""}${it.status === "failed" || cut ? " is-failed" : ""}`, html:
      uiText("ui.ui.kit.window.panel.0991a54c95", {p0: String(icon(it.status === "failed" ? "fail" : "think")), p1: String(i + 1)}) +
      `<span class="st-meta">${esc(meta)}</span>${state ? `<span class="st-state">${esc(state)}</span>` : ""}</div>` +
      (thinking && modelProgressLabel(it) ? `<div class="muted" data-model-progress>${esc(modelProgressLabel(it))}</div>` : "") +
      (thinking ? modelPreviewHTML(it, key, live) : "") +
      (it.error ? `<div class="st-err">${esc(clip(it.error, 400))}</div>` : "") });
    (it.tools || []).forEach((t, j) => {
      const tkey = "tool:" + (t.call_id || `${key}:${j}`);
      const emptyDelivery = t.tool === "telegram.deliver" && (t.args as { text_chars?: number } | null)?.text_chars === 0;
      // Доставка ядра без единого знака — не её действие: слово ушло рукой reply. Не шум в ленте.
      if (emptyDelivery && !(t.args as { media_count?: number } | null)?.media_count) return;
      const summary=toolSummary(t,live);
      rows.push({key:tkey,cls:`st st-hand tool-row${summary.active?' is-live':''}${summary.failed?' is-failed':''}${summary.attention?' is-attention':''}`,html:
        `<button type="button" class="st-line st-toggle" aria-expanded="false">`+
        `<span class="tool-outcome" title="${esc(summary.label)}" aria-label="${esc(summary.label)}">${summary.icon}</span>`+
        `<code class="st-label">${esc(globalThis.document?.querySelector("#app")?.classList.contains("claude-layout") ? (ACTIONS[t.tool || ""] || t.tool || uiText("ui.ui.kit.window.panel.ea299cc892")) : (t.tool || uiText("ui.ui.kit.window.panel.ea299cc892")))}</code><span class="st-what" title="${esc(summary.target)}">${esc(clip(summary.target.replace(/\s+/g,' '),180))}</span>`+
        `<span class="st-state">${esc(summary.state)}</span><span class="st-duration">${esc(summary.duration)}</span></button>`+
        uiText("ui.ui.kit.window.panel.1d741521b5", {p0: String(toolTraceHTML(t,tkey,runId)), p1: String(i+1), p2: String(meta?' · '+esc(meta):'')})});
    });
    if (it.text || it.text_ref) {
      rows.push({ key: "text:" + key, cls: "st st-word", html:
        uiText("ui.ui.kit.window.panel.853e189b81", {p0: String(icon("word"))}) +
        textBox("text:" + key, it.text || "", { truncated: !it.text || !!it.text_truncated, ref: it.text_ref, run: runId }) });
    }
  });
  const term = d.manifest?.terminal || {};
  if (term.status) {
    const t = terminalLabel(term.status, term.reason || "");
    rows.push({ key: "end", cls: `st st-end${t.failed ? " is-failed" : ""}`, html:
      `<div class="st-line">${icon(t.failed ? "fail" : "end")}<span class="st-label">${esc(t.label)}</span>` +
      `${term.reason ? `<span class="st-what">${esc(clip(term.reason, 160))}</span>` : ""}</div>` });
  } else if (!(d.iterations || []).length) {
    rows.push({ key: "wait", cls: "st st-think is-live", html: `<div class="st-line">${icon("think")}<span class="st-label">${live ? uiText("ui.ui.kit.window.panel.51649a4714") : uiText("ui.ui.kit.window.panel.43c031d88f")}</span></div>` });
  }
  const strip = withFrame ? frameStripHTML(d, uiText("ui.ui.kit.window.panel.57a07279ab"), uiText("ui.ui.kit.window.panel.48c1ccd337")) : "";
  if (strip) rows.push({ key: "frame", cls: "st st-frame", html: strip });
  return rows;
}

function openLink(d: RunDetail): string {
  const raw = String(d.manifest?.chat_id ?? "");
  const room = raw === LEGACY_WINDOW_KEY ? "window" : raw;
  if (!room) return "";
  return uiText("ui.ui.kit.window.panel.399adcd70a", {p0: String(esc(room)), p1: String(esc(d.manifest?.created_at || ""))});
}

// ---------------------------------------------------------------- колонка

interface Col {
  box: HTMLElement;
  claude: boolean;
  room: string;
  inner: HTMLElement;
  head: HTMLElement;
  strip: HTMLElement;
  list: KeyedList<TurnRow>;
  empty: HTMLElement;
  scroller: Scroller;
  stripHTML: string;
  painted: boolean;
}
let col: Col | null = null;
let forgeRoot: HTMLElement | null = null;
let forgeView: ReturnType<typeof forgePanel> | null = null;
let workRoot: HTMLElement | null = null;
/** Details are readable on opening a turn; remember only the owner's collapses. */
const openSteps = new Map<string, KeyedList<StepRow>>();
const openedHands = new Set<string>();
/** Раскрыты окном, а не владельцем: идущий ход. Закончился — сворачиваем сами. */
const autoOpen = new Set<string>();
let liveTimer = 0;
let liveBusy = false;
let metaQueue: string[] = [];
let metaBusy = false;

function panelBox(): HTMLElement {
  return q<HTMLElement>("#panel");
}

function mountCol(): Col {
  const box = panelBox();
  if (col) scroll.unmountColumn(col.scroller);
  // This subtree belongs to the selected agent, not the selected conversation.
  // Keep its keyed expansions/payload cursor when only the room changes.
  const claude = q<HTMLElement>("#app").classList.contains("claude-layout");
  if (!claude) {
    if (!forgeRoot) {
      forgeRoot = document.createElement('section'); forgeRoot.className = 'turns-forge';
      forgeView = forgePanel(forgeRoot, undefined, 2500, {compact: true,
        onPlans: () => dispatchEvent(new CustomEvent('frame-go', {detail: {view: 'now', openAgents: true}}))});
    }
    if (!workRoot) {
      workRoot=document.createElement('section');
      const renderWork=workActivity(workRoot,{reviewers:false});
      observeActivity(()=>cfg.base+'\n'+cfg.key+'\n'+cfg.agent,value=>{renderWork(value);forgeView?.setReviewers(value)});
    }
  }
  box.innerHTML = uiText("ui.ui.kit.window.panel.77c204938f");
  const inner = box.querySelector<HTMLElement>(".turns-inner")!;
  if (!claude && forgeRoot && workRoot) {
    inner.append(forgeRoot);
    inner.prepend(workRoot);
    forgeView!.start();
  }
  const c: Col = {
    box,
    claude,
    room: S.room,
    inner,
    head: box.querySelector<HTMLElement>(".turns-head")!,
    strip: box.querySelector<HTMLElement>(".turns-strip")!,
    empty: box.querySelector<HTMLElement>(".turns-empty")!,
    list: new KeyedList<TurnRow>(box.querySelector<HTMLElement>(".turns")!, {
      key: (r) => r.id,
      create: turnEl,
      same: (a, b) => a.status === b.status && a.title === b.title && a.cause === b.cause && a.at === b.at,
      update: (el, r, prev) => {
        fillTurn(el, r);
        if (r.live && !el.classList.contains("open")) { autoOpen.add(r.id); void openTurn(el, r.id, true); }
        else if (prev.live && !r.live && autoOpen.has(r.id)) { autoOpen.delete(r.id); closeTurn(el, r.id); }
      },
    }),
    scroller: scroll.mountColumn(box, inner),
    stripHTML: "",
    painted: false,
  };
  if (claude) {
    c.head.querySelector(".turns-title")!.textContent = uiText("ui.ui.kit.steps.b517109e50");
    const source = q<HTMLButtonElement>("#toggle-panel");
    const close = document.createElement("button");
    close.type = "button";
    close.className = "turns-close edge-button";
    close.innerHTML = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="m5.5 5.5 9 9M14.5 5.5l-9 9" /></svg>';
    close.title = source.title;
    close.setAttribute("aria-label", source.getAttribute("aria-label") || source.title);
    close.addEventListener("click", () => source.click());
    c.head.append(close);
  }
  if (!box.dataset.turnsBound) {
    box.dataset.turnsBound = "1";
    box.addEventListener("click", onClick);
  }
  return c;
}

function turnEl(r: TurnRow): HTMLElement {
  const el = document.createElement("article");
  el.className = "turn";
  el.setAttribute("role", "listitem");
  el.innerHTML = `<button type="button" class="turn-head" aria-expanded="false">
      <span class="turn-time"></span><span class="turn-dot"></span>
      <span class="turn-text"><span class="turn-title"></span><span class="turn-cause"></span><span class="turn-meta"></span></span>
    </button>
    <div class="turn-body" hidden></div>${resetRunHTML(r.id)}`;
  bindRunReset(el);
  fillTurn(el, r);
  const d = S.evCache.get(r.id) as RunDetail | undefined;
  if (d) setMeta(el, d);
  else metaQueue.push(r.id);
  if (r.live && !S.evOpen.has(r.id)) autoOpen.add(r.id);
  if (S.evOpen.has(r.id) || r.live) void openTurn(el, r.id, false);
  return el;
}

function fillTurn(el: HTMLElement, r: TurnRow) {
  el.dataset.run = r.id;
  el.dataset.status = r.status;
  const reset=el.querySelector<HTMLElement>('.run-reset');
  if(reset)reset.hidden=!r.live;
  el.querySelector(".turn-time")!.textContent = fmtTime(r.at);
  el.querySelector(".turn-title")!.textContent = r.title;
  const cause = el.querySelector<HTMLElement>(".turn-cause")!;
  cause.textContent = r.cause;
  cause.hidden = !r.cause;
  el.querySelector(".turn-dot")!.setAttribute("title", { live: uiText("ui.ui.kit.window.panel.3fc5a17431"), done: uiText("ui.ui.kit.window.panel.450efe162e"), failed: uiText("ui.ui.kit.window.panel.53bfff06e4"), silent: uiText("ui.ui.kit.window.panel.06253fce37"), attention:uiText('run.outcome.uncertain') }[r.status]);
}

function liveTurnCause(id: string, detail?: RunDetail): string {
  return detail?.id === id ? clean(runOriginText(detail.origin)) : "";
}

function setMeta(el: HTMLElement, d: RunDetail) {
  if (d.id !== el.dataset.run) return;
  const m = el.querySelector<HTMLElement>(".turn-meta");
  if (m) m.textContent = metaOf(d);
  if (el.dataset.status === "live") {
    const cause = el.querySelector<HTMLElement>(".turn-cause");
    if (cause) {
      cause.textContent = liveTurnCause(el.dataset.run || "", d);
      cause.hidden = !cause.textContent;
    }
  }
}

async function runDetail(runId: string, fresh = false): Promise<RunDetail | undefined> {
  const publish = (detail: RunDetail) => {
    if (detail.manifest?.status === "running") dispatchEvent(new CustomEvent("frame-run-detail", { detail }));
    return detail;
  };
  if (!fresh) {
    const cached = S.evCache.get(runId) as RunDetail | undefined;
    if (cached) return publish(cached);
  }
  try {
    const d = await api<RunDetail>("/api/run/" + encodeURIComponent(runId));
    S.evCache.set(runId, d);
    return publish(d);
  } catch {
    return undefined;
  }
}

/** Подписи «шаги · руки · время» — фоном, по одному ходу, чтобы не бить канал залпом. */
async function drainMeta() {
  if (metaBusy) return;
  metaBusy = true;
  try {
    while (metaQueue.length && col) {
      const id = metaQueue.shift()!;
      const el = col.list.element(id);
      if (!el) continue;
      const d = await runDetail(id);
      if (d && el.isConnected) setMeta(el, d);
    }
  } finally {
    metaBusy = false;
  }
}

/** Раскрыть ход: шаги строками, высота растёт плавно. */
async function openTurn(el: HTMLElement, id: string, animate: boolean) {
  const body = el.querySelector<HTMLElement>(".turn-body")!;
  const head = el.querySelector<HTMLElement>(".turn-head")!;
  el.classList.add("open");
  head.setAttribute("aria-expanded", "true");
  S.evOpen.add(id);
  let steps = openSteps.get(id);
  if (!steps) {
    body.innerHTML = `<div class="st-list"></div>`;
    steps = new KeyedList<StepRow>(body.querySelector<HTMLElement>(".st-list")!, {
      key: (s) => s.key,
      create: stepEl,
      same: (a, b) => a.html === b.html && a.cls === b.cls,
      update: (node, s) => {
        const previews = openPreviews(node);
        node.className = s.cls;
        node.innerHTML = s.html;
        restorePreviews(node, previews);
        restoreHand(node, id, s.key);
      },
    });
    openSteps.set(id, steps);
  }
  const cached = S.evCache.get(id) as RunDetail | undefined;
  const first = el.parentElement?.firstElementChild === el;
  slide(body, true, { animate, mutate: () => {
    if (cached) steps!.set(stepRows(cached, !first), { animate: false });
    body.classList.toggle("loading", !cached);
  } });
  const live = el.dataset.status === "live";
  const d = await runDetail(id, live || !cached);
  if (!el.isConnected || !S.evOpen.has(id)) return;
  if (!d) {
    slide(body, true, { animate, mutate: () => {
      body.classList.remove("loading");
      if (!cached) { openSteps.delete(id); body.innerHTML = uiText("ui.ui.kit.window.panel.38ffbd4a82"); }
    } });
    return;
  }
  setMeta(el, d);
  col?.scroller.preserve(() => slide(body, true, { animate, mutate: () => {
    body.classList.remove("loading");
    // The parent owns this reveal; simultaneous row growth would change its target.
    steps!.set(stepRows(d, !first), { animate: false });
    let full = body.querySelector<HTMLDetailsElement>(".turn-full");
    if (!col?.claude && !full) {
      full = document.createElement("details"); full.className = "turn-full";
      full.innerHTML = uiText("ui.ui.kit.window.panel.bde953eb09");
      body.append(full);
      full.addEventListener("toggle", () => { if (full!.open) renderSteps(full!.querySelector<HTMLElement>(".turn-full-body")!, S.evCache.get(id) as RunDetail || d); });
    }
  } }));
}

function closeTurn(el: HTMLElement, id: string) {
  const body = el.querySelector<HTMLElement>(".turn-body")!;
  el.classList.remove("open");
  el.querySelector(".turn-head")!.setAttribute("aria-expanded", "false");
  S.evOpen.delete(id);
  slide(body, false, { done: () => {
    if (!S.evOpen.has(id)) { body.hidden = true; body.innerHTML = ""; openSteps.delete(id); }
  } });
}

function stepEl(s: StepRow): HTMLElement {
  const node = document.createElement("div");
  node.className = s.cls;
  node.innerHTML = s.html;
  return node;
}

function openPreviews(node: HTMLElement): Set<string> {
  return new Set([...node.querySelectorAll<HTMLDetailsElement>(".model-preview-thinking[open]")]
    .map(detail => detail.dataset.detail || ""));
}

function restorePreviews(node: HTMLElement, open: Set<string>): void {
  for (const detail of node.querySelectorAll<HTMLDetailsElement>(".model-preview-thinking")) {
    if (open.has(detail.dataset.detail || "")) detail.open = true;
  }
}

/** The PWA uses exactly the desktop's compact action rows and trace markup. */
export function mountActionSteps(host: HTMLElement) {
  const expanded=new Set<string>();
  function paint(node: HTMLElement,row: StepRow) {
    const previews=openPreviews(node);
    node.className=row.cls;node.dataset.actionStep=row.key;node.innerHTML=row.html;
    restorePreviews(node,previews);
    const toggle=node.querySelector<HTMLElement>('.st-toggle'),body=node.querySelector<HTMLElement>('.st-detail');
    if(toggle&&body){const open=expanded.has(row.key);toggle.setAttribute('aria-expanded',String(open));body.hidden=!open;}
  }
  const rows=new KeyedList<StepRow>(host,{key:row=>row.key,
    create:row=>{const node=document.createElement('div');paint(node,row);return node},
    same:(a,b)=>a.html===b.html&&a.cls===b.cls,update:(node,row)=>paint(node,row)});
  host.addEventListener('click',event=>{
    const toggle=(event.target as HTMLElement).closest<HTMLElement>('.st-toggle');
    if(!toggle||!host.contains(toggle))return;
    const node=toggle.closest<HTMLElement>('[data-action-step]'),body=node?.querySelector<HTMLElement>('.st-detail');
    if(!node||!body)return;
    const id=node.dataset.actionStep!;const open=!expanded.has(id);
    if(open)expanded.add(id);else expanded.delete(id);
    toggle.setAttribute('aria-expanded',String(open));body.hidden=!open;
  });
  return (detail: RunDetail)=>rows.set(stepRows(detail,false),{animate:false});
}

/** Manual expansion survives live receipt updates; new actions start compact. */
function restoreHand(node: HTMLElement, runId: string, key: string) {
  const btn = node.querySelector<HTMLElement>(".st-toggle");
  const det = node.querySelector<HTMLElement>(".st-detail");
  const open = openedHands.has(runId + "/" + key);
  if (btn && det) { btn.setAttribute("aria-expanded", String(open)); det.hidden = !open; node.classList.toggle("open", open); }
}

function onClick(e: MouseEvent) {
  const t = e.target as HTMLElement;
  const go = t.closest<HTMLElement>("[data-go]");
  if (go) {
    e.preventDefault();
    dispatchEvent(new CustomEvent("frame-go", { detail: go.dataset.go }));
    return;
  }
  const hand = t.closest<HTMLElement>(".st-toggle");
  if (hand) {
    const node = hand.closest<HTMLElement>(".st")!;
    const det = node.querySelector<HTMLElement>(".st-detail");
    const runId = hand.closest<HTMLElement>(".turn")?.dataset.run || "";
    const key = node.dataset.key || "";
    if (!det) return;
    // During closing it is still visible. Toggle the requested state, not hidden.
    const open = !openedHands.has(runId + "/" + key);
    hand.setAttribute("aria-expanded", String(open));
    node.classList.toggle("open", open);
    if (open) { openedHands.add(runId + "/" + key); slide(det, true); }
    else { openedHands.delete(runId + "/" + key); slide(det, false); }
    return;
  }
  const head = t.closest<HTMLElement>(".turn-head");
  if (head) {
    const el = head.closest<HTMLElement>(".turn")!;
    const id = el.dataset.run || "";
    autoOpen.delete(id); // владелец решил сам — окно больше не сворачивает за него
    if (el.classList.contains("open")) closeTurn(el, id);
    else void openTurn(el, id, true);
  }
}

// ---------------------------------------------------------------- живой ход

/** Идёт ли сейчас ход в текущей комнате (по состоянию движка и манифесту). */
function liveRunId(): string {
  if (foreignHarness()) {
    // Чужой код агента: сердцебиения нет — свежий запуск в статусе running этой
    // комнаты и есть идущий ход.
    const run = S.runs.find((x) => {
      if (x.status !== "running" || !runIsRecent(x)) return false;
      let key = String(x.chat_id ?? "");
      if (key === LEGACY_WINDOW_KEY) key = WINDOW_ROOM;
      return key === S.room;
    });
    return run ? run.id : "";
  }
  const r = S.agentState?.runner;
  // Сон — не ход (ревью 26.09): у него нет прогона, и «идущего хода» он не рисует.
  if (!r || !r.alive || !r.busy || !r.run || r.run === "sleep") return "";
  const run = S.runs.find((x) => x.id === r.run);
  if (!run) return r.run; // манифеста в списке ещё нет — покажем как есть
  let key = String(run.chat_id ?? "");
  if (key === LEGACY_WINDOW_KEY) key = WINDOW_ROOM;
  if (run.chat_id == null) return r.run;
  // The selected agent's current work remains visible while another chat is
  // open. Historical turns still come from the selected conversation only.
  return r.run;
}

function liveSince(runId: string): string {
  const r = S.agentState?.runner;
  if (r?.since && r.busy) return fmtDur(Date.now() / 1000 - r.since);
  const run = S.runs.find((x) => x.id === runId);
  const at = new Date(run?.created_at ?? "").getTime();
  return isNaN(at) ? "" : fmtDur((Date.now() - at) / 1000);
}

export async function render(): Promise<void> {
  if (!col || !col.box.isConnected || col.box.firstElementChild !== col.inner || col.room !== S.room) {
    openSteps.clear();
    col = mountCol();
  }
  const c = col;
  c.head.querySelector(".turns-room")!.textContent = S.roomName;
  forgeView?.start();
  let turns: Turn[];
  try {
    turns = await api<Turn[]>("/api/chat-turns/" + encodeURIComponent(S.room));
  } catch (e) {
    c.empty.hidden = false;
    c.empty.innerHTML = failHTML(e);
    bindFail(c.empty, () => void render());
    return;
  }
  if (col !== c) return;
  const byRun = new Map(S.runs.map((r) => [r.id, r]));
  const liveId = liveRunId();
  const mapped = turns.slice().reverse().map((t) => rowOf(t, byRun.get(t.run_id), liveId));
  const rows = c.claude ? mapped.filter((row) => row.id === liveId) : mapped;
  // Идущий ход, которого ещё нет в chat-turns (слово не сказано), — сверху.
  if (liveId && !rows.some((r) => r.id === liveId)) {
    const run = byRun.get(liveId);
    rows.unshift({ id: liveId, status: "live", at: run?.created_at || new Date().toISOString(), title: uiText("ui.ui.kit.window.panel.364ebeb2cb"), cause: liveTurnCause(liveId, S.evCache.get(liveId) as RunDetail | undefined), live: true });
  }
  // Silent runs disappear instead of receiving a completed row. KeyedList
  // removes their DOM, but these maps would retain the detached steps and the
  // full-detail toggle's captured payload indefinitely (14.11 WebView leak).
  const visible = new Set(rows.map(r => r.id));
  for (const id of openSteps.keys()) if (!visible.has(id)) openSteps.delete(id);
  for (const id of S.evOpen) if (!visible.has(id)) S.evOpen.delete(id);
  for (const id of autoOpen) if (!visible.has(id)) autoOpen.delete(id);
  for (const key of openedHands) if (!visible.has(key.slice(0, key.indexOf('/')))) openedHands.delete(key);
  c.head.querySelector(".turns-n")!.textContent = rows.length ? String(rows.length) : "";
  c.empty.hidden = rows.length > 0;
  if (!rows.length) {
    if (c.claude) c.empty.innerHTML = uiText("ui.ui.kit.window.panel.no_active_run");
    else c.empty.innerHTML = uiText("ui.ui.kit.window.panel.a94414bd84");
  }
  c.scroller.preserve(() => c.list.set(rows, { animate: c.painted }));
  c.painted = true;
  void paintStrip(rows);
  void drainMeta();
  scheduleLive(!!liveId);
}

/** Кадр последнего хода — одной тонкой полосой над лентой ходов. */
async function paintStrip(rows: TurnRow[]) {
  const c = col;
  if (!c) return;
  const first = rows[0];
  if (c.claude || !first) {
    c.strip.parentElement!.hidden = true;
    return;
  }
  const d = await runDetail(first.id, first.live);
  if (col !== c) return;
  const html = frameStripHTML(d, first.live ? uiText("ui.ui.kit.window.panel.7ef2fb1e98") : uiText("ui.ui.kit.window.panel.938930aa56"), uiText("ui.ui.kit.window.panel.48c1ccd337"));
  c.strip.parentElement!.hidden = !html;
  if (html === c.stripHTML) return;
  c.stripHTML = html;
  c.scroller.preserve(() => { c.strip.innerHTML = html; });
}

/** Пока руннер занят, шаги идущего хода перечитываются раз в полторы секунды. */
function scheduleLive(on: boolean) {
  clearTimeout(liveTimer);
  if (!on) return;
  liveTimer = window.setTimeout(() => void refreshLive(), 1500);
}

async function refreshLive() {
  if (S.view !== "talk" || !col) return;
  if (liveBusy) { scheduleLive(true); return; }
  const id = liveRunId();
  const el = id ? col.list.element(id) : undefined;
  if (!id || !el) {
    void render();
    return;
  }
  liveBusy = true;
  try {
    const d = await runDetail(id, true);
    const detail = d?.id === id ? d : undefined;
    if (detail && el.isConnected) setMeta(el, detail);
    const meta = el.querySelector<HTMLElement>(".turn-meta");
    if (meta) meta.textContent = [liveSince(id), metaOf(detail)].filter(Boolean).join(" · ");
    const steps = openSteps.get(id);
    if (d?.id === id && el.isConnected) {
      col.scroller.preserve(() => {
        if (steps) steps.set(stepRows(d, false), { animate: true });
        const full = el.querySelector<HTMLDetailsElement>(".turn-full");
        if (full?.open) renderSteps(full.querySelector<HTMLElement>(".turn-full-body")!, d);
      });
      const last = d.iterations?.at(-1);
      const tool = last?.tools?.find(t => !t.result && !t.error);
      const label = tool ? (ACTIONS[tool.tool || ""] || tool.tool || uiText("ui.ui.kit.window.panel.c2f9a3201f")) : last && !last.text && !last.tools?.length ? uiText("ui.ui.kit.window.panel.8176f94e66") : uiText("ui.ui.kit.window.panel.2abe828bb4");
      dispatchEvent(new CustomEvent("frame-live-action", { detail: label }));
    }
  } catch {
    // Краткий обрыв связи не должен останавливать обновление действий.
  } finally {
    liveBusy = false;
  }
  scheduleLive(true);
}

/** Состояние обновилось: руннер занят или только что освободился. */
export function tick(busy: boolean) {
  if (S.view !== "talk") return;
  const live = !!col && [...col.list.container.children].some((n) => (n as HTMLElement).dataset.status === "live");
  if (busy !== live) void render();
}

/** Событие вызова модели — шаги живого хода могли прибавиться. */
export function onLlm() {
  if (S.view !== "talk") return;
  clearTimeout(liveTimer);
  liveTimer = window.setTimeout(() => void refreshLive(), 300);
}

export async function revealLiveRun() {
  await render();
  const id = liveRunId();
  const el = id ? col?.list.element(id) : undefined;
  if (id && el) { await openTurn(el, id, true); el.querySelector<HTMLElement>(".turn-head")?.focus({ preventScroll: true }); }
}

export function onRunEvent(runId: string) {
  S.evCache.delete(runId);
  onLlm();
}

/** Leaving chat detaches observation only; Forge work is owned by the runtime. */
export function dispose() {
  clearTimeout(liveTimer);
  forgeView?.stop();
}
