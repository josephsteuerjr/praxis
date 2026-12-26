import { workerInspector } from "./worker-inspector";
import { t } from "../../lang/lang";
import { ACTIONS, subject, type RunDetail, type ToolDetail } from "../steps";
import { toolTarget } from "../tool-lens";
import { api, cfg } from "./api";
import { humanError } from "./lib";
import * as scroll from "./scroll";
import { activityWords } from "./session";
import { foreignHarness, LEGACY_WINDOW_KEY, runIsRecent, S, WINDOW_ROOM, type AgentState } from "./state";

type Iteration = NonNullable<RunDetail["iterations"]>[number];
interface Step {
  key: string;
  label: string;
  data: ToolDetail | Omit<Iteration, "tools">;
  ref?: { id: string; field: "result" | "text" };
}
interface SavedResult { text?: string; model_text?: string; complete?: boolean }

function toolName(tool: ToolDetail): string {
  return ACTIONS[tool.tool || ""] || tool.tool || t("ui.ui.kit.window.panel.ea299cc892");
}

function targetOf(tool: ToolDetail): string {
  return tool.target || toolTarget(tool.tool || "", tool.args) || subject(tool.args);
}

function toolCaption(tool: ToolDetail, target = targetOf(tool)): string {
  if (["reply", "telegram.deliver"].includes(tool.tool || "")) return t("turn_activity.answer");
  if (["edit", "edit_file"].includes(tool.tool || "") && target) {
    return t("turn_activity.editing", { path: target });
  }
  return [toolName(tool), target].filter(Boolean).join(" · ");
}

function steps(detail?: RunDetail): Step[] {
  return (detail?.iterations || []).flatMap(({ tools, ...model }, index) => {
    const key = model.call_id || String(model.seq ?? index);
    const result: Step[] = [];
    if (model.status !== "running" && (model.text || model.text_ref || model.error)) {
      result.push({
        key: `model:${key}`,
        label: model.error ? t("ui.ui.kit.window.panel.286475bfb9") : model.model || t("ui.ui.kit.window.views.forge.panel.28b4e08b49"),
        data: model,
        ref: model.text_ref ? { id: model.text_ref, field: "text" } : undefined,
      });
    }
    for (const [i, tool] of (tools || []).entries()) {
      result.push({
        key: `tool:${key}:${tool.call_id || tool.seq || i}`, label: toolCaption(tool), data: tool,
        ref: tool.result?.result_id ? { id: tool.result.result_id, field: "result" } : undefined,
      });
    }
    return result;
  });
}

function mountSteps(host: HTMLElement, raw: boolean) {
  const rows = new Map<string, { el: HTMLElement; label: HTMLElement; update?: (step: Step) => void }>();
  return (run: string, values: Step[]) => {
    const keep = new Set<string>();
    let before = host.firstChild;
    for (const step of values) {
      const key = `${run}/${step.key}`;
      keep.add(key);
      let row = rows.get(key);
      if (!row) {
        const label = document.createElement(raw ? "summary" : "div");
        if (raw) {
          const el = document.createElement("details");
          const payload = document.createElement("pre");
          const note = document.createElement("p");
          note.className = "activity-json-note";
          note.hidden = true;
          el.append(label, payload, note);
          let requested: { id: string } | undefined;
          let full: SavedResult | undefined;
          let failed = false;
          const paint = () => {
            if (!el.open) return;
            const ref = current.ref;
            if (requested?.id !== ref?.id) {
              requested = undefined;
              full = undefined;
              failed = false;
            }
            if (ref && !requested) {
              const ticket = { id: ref.id };
              requested = ticket;
              void api<SavedResult>(`/api/run/${encodeURIComponent(run)}/result/${encodeURIComponent(ref.id)}`)
                .then(value => {
                  if (requested !== ticket) return;
                  full = value;
                  failed = typeof value?.text !== "string";
                  paint();
                }, () => {
                  if (requested !== ticket) return;
                  failed = true;
                  paint();
                });
            }
            let data: object = current.data;
            if (ref && full && typeof full.text === "string") {
              if (ref.field === "result") {
                data = { ...data, result: { ...(data as ToolDetail).result, full: full.text, complete: full.complete } };
              } else {
                data = { ...data, text: full.model_text ?? full.text, text_truncated: full.complete === false };
              }
            }
            const json = JSON.stringify(data, null, 2);
            if (payload.textContent !== json) payload.textContent = json;
            note.hidden = !ref || (!failed && full?.complete !== false);
            if (!note.hidden) note.textContent = t(failed ? "turn_activity.result_unavailable" : "turn_activity.result_partial");
          };
          let current = step;
          el.addEventListener("toggle", () => {
            if (!el.open) {
              requested = undefined;
              full = undefined;
              failed = false;
              payload.textContent = "";
              note.hidden = true;
              return;
            }
            paint();
          });
          row = { el, label, update: value => {
            if (current === value) return;
            current = value;
            paint();
          } };
        } else {
          row = { el: label, label };
        }
        rows.set(key, row);
      }
      if (row.label.textContent !== step.label) row.label.textContent = step.label;
      row.update?.(step);
      if (row.el !== before) host.insertBefore(row.el, before);
      before = row.el.nextSibling;
    }
    for (const [key, row] of rows) {
      if (keep.has(key)) continue;
      row.el.remove();
      rows.delete(key);
    }
  };
}

interface Receipt {
  node: HTMLDetailsElement;
  label: HTMLElement;
  paint: ReturnType<typeof mountSteps>;
  rows: Step[];
  detail?: RunDetail;
  eventSeq?: number;
  empty?: boolean;
  anchor?: HTMLElement;
  source?: string;
  status?: string;
  reading?: object;
  readError?: string;
}

let side: ReturnType<typeof mountSteps> | undefined;
let sideEmpty: HTMLElement | undefined;
let chat: HTMLElement | undefined;
let scope = "";
let active = "";
let selected = "";
let timer = 0;
let request: { run: string; scope: string } | undefined;
const receipts = new Map<string, Receipt>();

let workers: ReturnType<typeof workerInspector> | undefined;
export function inspectWorkers(on: boolean) { workers?.watch(on); }

export function mountSide(host: HTMLElement): void {
  const list = document.createElement("div");
  list.className = "activity-steps activity-steps-raw";
  sideEmpty = document.createElement("p");
  sideEmpty.className = "activity-empty";
  host.append(list, sideEmpty);
  workers = workerInspector(host, list, sideEmpty);
  side = mountSteps(list, true);
  paintSide();
}

function paintSide(): void {
  const id = selected || active;
  const value = receipts.get(id);
  const rows = value?.rows || [];
  side?.(id, rows);
  if (sideEmpty) {
    sideEmpty.hidden = rows.length > 0 || !!workers?.selected();
    sideEmpty.textContent = value?.readError || t(id ? "turn_activity.waiting_steps" : "turn_activity.no_steps");
  }
}

function inRoom(key: string | number | undefined | null): boolean {
  return key != null && (String(key) === S.room || (key === LEGACY_WINDOW_KEY && S.room === WINDOW_ROOM));
}

function ownWindow(id: string): boolean {
  const a = S.agentState?.activity;
  return !!a && a.run_id === id && S.room === WINDOW_ROOM && a.chat_id === ""
    && !a.origin_ids?.length && ["task_window", "coding_window", "wake"].includes(a.kind)
    && !S.runs.some(run => run.id === id && run.chat_id);
}

function activeRun(): string {
  const { activity, runner } = S.agentState || {};
  if (foreignHarness()) return S.runs.find(r => inRoom(r.chat_id) && r.status === "running" && runIsRecent(r))?.id || "";
  if (!runner?.alive || !runner.busy || !runner.run || runner.run === "sleep") return "";
  if (S.agentState && "activity" in S.agentState && (!activity || activity.run_id !== runner.run)) return "";
  if (ownWindow(runner.run)) return runner.run;
  const run = S.runs.find(r => r.id === runner.run);
  const key = activity?.run_id === runner.run && activity.chat_id ? activity.chat_id : run?.chat_id;
  return inRoom(key) ? runner.run : "";
}

function activityCaption(id: string, detail?: RunDetail): string {
  const iteration = detail?.iterations?.at(-1);
  const tools = detail?.iterations?.flatMap(i => i.tools || []) || [];
  const last = tools.at(-1);
  const activity = clocks.get(scope)?.phase;
  const phase = activity?.run_id === id ? activity.phase : iteration?.status === "running" ? "model" : "";
  if (phase === "tool") {
    const tool = [...tools].reverse().find(item => item.tool === activity?.tool && !item.finished_at && !item.result);
    return toolCaption(tool || { tool: activity?.tool });
  }
  if (phase === "model") {
    if (iteration?.status === "running" && iteration.preview?.reply) return t("turn_activity.answer");
    if (last && ["edit", "edit_file"].includes(last.tool || "") && ["ok", "confirmed"].includes(last.outcome || "")) {
      const path = targetOf(last);
      if (path) return t("turn_activity.edited_thinking", { path });
    }
    return t("turn_activity.thinking");
  }
  return activityWords({ run_id: id, phase: "working", chat_id: S.room, kind: "", tool: "" });
}

function receipt(id: string): Receipt {
  const cached = receipts.get(id);
  if (cached) return cached;
  const node = document.createElement("details");
  const label = document.createElement("summary");
  const body = document.createElement("div");
  node.className = "turn-activity";
  node.dataset.run = id;
  body.className = "activity-steps";
  node.append(label, body);
  const value: Receipt = { node, label, paint: mountSteps(body, false), rows: [] };
  node.addEventListener("toggle", () => {
    if (receipts.get(id) !== value) return;
    if (node.open) {
      selected = id;
      if (!value.reading && id !== active && (!value.detail || !terminal(value.status))) void refresh(id);
    } else {
      if (selected === id) selected = "";
      releaseClosed(id, value);
    }
    paintSide();
  });
  receipts.set(id, value);
  return value;
}

// The message can outlive hundreds of large tool results. Keep its status and
// freshness cursor, then re-read the exact run when the owner expands it.
function releaseClosed(id: string, value: Receipt) {
  if (id === active || id === selected || value.node.open) return;
  value.readError = undefined;
  if (!value.detail) return;
  value.detail = undefined;
  value.rows = [];
  value.paint(id, value.rows);
}

function terminal(status?: string) {
  return ["done", "cancelled", "canceled", "failed"].includes(status || "");
}

function observedStatus(id: string, value: Receipt) {
  const run = S.runs.find(r => r.id === id);
  const listed = run?.terminal_status || run?.status;
  if (!listed || terminal(value.status)) return value.status;
  // Without a cursor a legacy catalog cannot overrule a direct observation.
  if ((run?.event_seq ?? -1) > (value.eventSeq ?? -1)) return listed;
  return value.status || listed;
}

function historyCaption(id: string, value: Receipt) {
  const status = observedStatus(id, value);
  if (status === "in_doubt") return t("work.verify");
  if (status === "cancelled" || status === "canceled") return t("turn_activity.cancelled");
  if (status === "failed") return t("turn_activity.failed");
  if (status === "done" || (!status && value.anchor?.dataset.replyRun === id)) return t("turn_activity.done");
  return t("ui.ui.kit.steps.b517109e50");
}

function place(id: string, value: Receipt): void {
  if (!chat) return;
  const status = observedStatus(id, value);
  const uncertain = status === "in_doubt";
  const live = active === id && !uncertain && !terminal(status);
  const own = live && ownWindow(id);
  const caption = live ? activityCaption(id, value.detail) : historyCaption(id, value);
  const label = own ? t("ui.ui.kit.window.views.frame.2558660870", { p0: caption }) : caption;
  if (value.label.textContent !== label) value.label.textContent = label;
  value.node.dataset.live = String(live);
  value.node.hidden = !live && !uncertain && !!value.empty && !terminal(status);
  if (value.node.hidden && selected === id) selected = "";
  releaseClosed(id, value);
  value.paint(id, value.rows);
  if (own) {
    // This is a live status, never a reply to a previous owner message.
    value.anchor = undefined;
    value.source = undefined;
  } else if (live && value.anchor?.dataset.replyRun !== id) {
    const runner = S.agentState?.runner;
    const activity = S.agentState?.activity;
    if (runner?.run === id && runner.source_id) value.source = runner.source_id;
    const messages = [...chat.querySelectorAll<HTMLElement>(".msg:not(.system):not(.pending)")].reverse();
    const origin = activity?.run_id === id ? activity.origin_ids?.at(-1) : "";
    if (value.source) value.anchor = messages.find(el => el.dataset.source === value.source);
    else if (origin) value.anchor = messages.find(el => el.dataset.messageId === origin);
    else {
      const start = runner?.since ? runner.since * 1000 : Date.parse(value.detail?.manifest?.created_at || "");
      // Legacy readers lack the ingress id. Never borrow a previous reply.
      value.anchor = messages.find(el => el.matches(".own") && (!Number.isFinite(start) || Date.parse(el.dataset.at || "") <= start));
    }
  }
  if (value.anchor && chat.contains(value.anchor)) {
    if (value.node.previousSibling !== value.anchor) value.anchor.after(value.node);
  } else if (live) {
    const feed = chat.querySelector(".feed");
    if (feed && value.node.previousSibling !== feed) feed.after(value.node);
  } else value.node.remove();
}

// A delayed heartbeat must not resurrect a superseded run, even after navigation.
let clockKey: typeof cfg.key;
const clocks = new Map<string, { run: string; since: number; seq: number; phase: AgentState["activity"]; closed: Set<string> }>();
function currentRun(key: string) {
  const state = S.agentState;
  const candidate = activeRun();
  const clock = clocks.get(key) || { run: "", since: 0, seq: 0, phase: undefined, closed: new Set<string>() };
  if (!clocks.has(key)) {
    if (clocks.size >= 100) clocks.delete(clocks.keys().next().value!);
    clocks.set(key, clock);
  }
  if (!candidate) return "";
  const since = state?.runner?.since || 0;
  const seq = state?.activity?.event_seq || 0;
  const status = receipts.get(candidate)?.status;
  if (terminal(status)) clock.closed.add(candidate);
  if (clock.closed.has(candidate) || (since && since < clock.since)) {
    return active === clock.run && !clock.closed.has(active) ? active : "";
  }
  if (clock.run && clock.run !== candidate) {
    clock.closed.add(clock.run);
    if (clock.closed.size > 200) clock.closed.delete(clock.closed.values().next().value!);
  }
  if (clock.run !== candidate || seq >= clock.seq) {
    Object.assign(clock, {run: candidate, since, seq, phase: state?.activity});
  }
  return candidate;
}

export function sync(root?: HTMLElement): void {
  if (root) chat = root;
  if (S.view !== "talk") return;
  if (clockKey !== cfg.key) {
    clocks.clear();
    scope = "";
    clockKey = cfg.key;
  }
  const key = JSON.stringify([cfg.base, cfg.agent, S.room]);
  if (key !== scope) {
    for (const value of receipts.values()) value.node.remove();
    receipts.clear();
    scope = key;
    request = undefined;
    pause();
    active = selected = "";
  }
  const id = currentRun(key);
  const previous = active;
  active = id;
  if (id !== previous) {
    pause();
    request = undefined;
    if (id) selected = "";
  }
  scroll.preserve(() => {
    for (const anchor of chat?.querySelectorAll<HTMLElement>(".msg[data-reply-run]:not([data-reply-run=''])") || []) {
      const run = anchor.dataset.replyRun!;
      receipt(run).anchor = anchor;
    }
    if (previous && previous !== id) place(previous, receipt(previous));
    if (id) place(id, receipt(id));
    for (const [run, value] of receipts) {
      if (run === id || run === previous) continue;
      if (value.anchor?.isConnected) {
        place(run, value);
      } else {
        value.node.remove();
        receipts.delete(run);
        if (selected === run) selected = "";
      }
    }
  });
  paintSide();
  if (previous && previous !== id && !terminal(receipts.get(previous)?.status)) void refresh(previous);
  if (id && !timer && !request) schedule(id === previous ? 250 : 0);
}

async function refresh(run: string): Promise<void> {
  const value = receipts.get(run);
  if (!value) return;
  const ticket = { run, scope };
  const live = run === active;
  value.reading = ticket;
  if (live) request = ticket;
  try {
    const detail = await api<RunDetail>(`/api/run/${encodeURIComponent(run)}`);
    if (scope !== ticket.scope || receipts.get(run) !== value || value.reading !== ticket || detail.id !== run) return;
    if ((detail.manifest?.event_seq ?? Infinity) < (value.eventSeq ?? 0)) return;
    if (terminal(value.status) && !terminal(detail.manifest?.status)) return;
    value.status = detail.manifest?.status;
    if (terminal(value.status)) clocks.get(scope)?.closed.add(run);
    value.readError = undefined;
    value.detail = detail;
    value.eventSeq = detail.manifest?.event_seq ?? value.eventSeq;
    value.rows = steps(detail);
    value.empty = !value.rows.length;
    if (live && run === active && terminal(value.status)) { sync(); return; }
    scroll.preserve(() => place(run, value));
    paintSide();
    if (live && run === active && detail.manifest?.status === "running") dispatchEvent(new CustomEvent("frame-run-detail", { detail }));
  } catch (error) {
    if (scope === ticket.scope && receipts.get(run) === value && value.reading === ticket && !value.detail
        && (value.node.open || run === active)) {
      value.readError = (error as { status?: number } | null)?.status === 404
        ? t("turn_activity.run_unavailable") : humanError(error).text;
      paintSide();
    }
  } finally {
    if (value.reading === ticket) value.reading = undefined;
    if (request === ticket) request = undefined;
    if (!request && !timer && active && S.view === "talk") schedule(1500);
  }
}

export function schedule(delay = 250): void {
  window.clearTimeout(timer);
  timer = active && !request ? window.setTimeout(() => {
    timer = 0;
    if (active && S.view === "talk") void refresh(active);
  }, delay) : 0;
}

export function pause(): void {
  window.clearTimeout(timer);
  timer = 0;
}

export function showActive(): void {
  selected = "";
  sync();
}
