import { t } from "../../lang/lang";
import { ACTIONS, subject, type RunDetail, type ToolDetail } from "../steps";
import { toolTarget } from "../tool-lens";
import { api, cfg } from "./api";
import { humanError } from "./lib";
import * as scroll from "./scroll";
import { activityWords } from "./session";
import { foreignHarness, LEGACY_WINDOW_KEY, runIsRecent, S, WINDOW_ROOM } from "./state";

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
          let requested = "";
          let full: SavedResult | undefined;
          let failed = false;
          const paint = () => {
            if (!el.open) return;
            const ref = current.ref;
            if (ref && requested !== ref.id) {
              requested = ref.id;
              full = undefined;
              failed = false;
              void api<SavedResult>(`/api/run/${encodeURIComponent(run)}/result/${encodeURIComponent(ref.id)}`)
                .then(value => {
                  if (requested !== ref.id) return;
                  full = value;
                  failed = typeof value?.text !== "string";
                  paint();
                }, () => {
                  if (requested !== ref.id) return;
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
            if (!el.open && failed) requested = "";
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
  anchor?: HTMLElement;
  reading?: object;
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

export function mountSide(host: HTMLElement): void {
  const list = document.createElement("div");
  list.className = "activity-steps activity-steps-raw";
  sideEmpty = document.createElement("p");
  sideEmpty.className = "activity-empty";
  host.append(list, sideEmpty);
  side = mountSteps(list, true);
  paintSide();
}

function paintSide(): void {
  const id = selected || active;
  const rows = receipts.get(id)?.rows || [];
  side?.(id, rows);
  if (sideEmpty) {
    sideEmpty.hidden = rows.length > 0;
    sideEmpty.textContent = t(id ? "turn_activity.waiting_steps" : "turn_activity.no_steps");
  }
}

function inRoom(key: string | number | undefined | null): boolean {
  return key != null && (String(key) === S.room || (key === LEGACY_WINDOW_KEY && S.room === WINDOW_ROOM));
}

function activeRun(): string {
  const { activity, runner } = S.agentState || {};
  if (foreignHarness()) return S.runs.find(r => inRoom(r.chat_id) && r.status === "running" && runIsRecent(r))?.id || "";
  if (!runner?.alive || !runner.busy || !runner.run || runner.run === "sleep") return "";
  const run = S.runs.find(r => r.id === runner.run);
  const key = activity?.run_id === runner.run && activity.chat_id ? activity.chat_id : run?.chat_id;
  return inRoom(key) ? runner.run : "";
}

function activityCaption(id: string, detail?: RunDetail): string {
  const iteration = detail?.iterations?.at(-1);
  const tools = detail?.iterations?.flatMap(i => i.tools || []) || [];
  const last = tools.at(-1);
  const activity = S.agentState?.activity;
  const phase = activity?.run_id === id ? activity.phase : iteration?.status === "running" ? "model" : "";
  if (phase === "tool") {
    const tool = [...tools].reverse().find(item => item.tool === activity?.tool && !item.finished_at && !item.result);
    return toolCaption(tool || { tool: activity?.tool });
  }
  if (phase === "model") {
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
  body.className = "activity-steps";
  node.append(label, body);
  const value: Receipt = { node, label, paint: mountSteps(body, false), rows: [] };
  node.addEventListener("toggle", () => {
    if (receipts.get(id) !== value) return;
    if (node.open) {
      selected = id;
      if (!value.detail && !value.reading && id !== active) void refresh(id);
    } else if (selected === id) selected = "";
    paintSide();
  });
  receipts.set(id, value);
  return value;
}

function place(id: string, value: Receipt): void {
  if (!chat) return;
  const live = active === id;
  const label = live ? activityCaption(id, value.detail) : t("ui.ui.kit.steps.b517109e50");
  if (value.label.textContent !== label) value.label.textContent = label;
  value.node.hidden = !live && !!value.detail && !value.rows.length;
  if (value.node.hidden && selected === id) selected = "";
  value.paint(id, value.rows);
  if ((!value.anchor?.isConnected || !value.node.isConnected) && live) {
    const messages = [...chat.querySelectorAll<HTMLElement>(".msg:not(.system)")].reverse();
    const start = S.agentState?.runner?.since ? S.agentState.runner.since * 1000
      : Date.parse(value.detail?.manifest?.created_at || S.runs.find(r => r.id === id)?.created_at || "");
    const since = Number.isFinite(start) ? Math.floor(start / 1000) * 1000 : Date.now();
    value.anchor = messages.find(el => Date.parse(el.dataset.at || "") <= since) || messages[0];
  }
  if (value.anchor?.isConnected && value.node.previousSibling !== value.anchor) value.anchor.after(value.node);
  // An autonomous run can produce steps before there is a visible chat message.
  if (!value.node.isConnected && live && !value.anchor) chat.querySelector(".feed")?.after(value.node);
}

export function sync(root?: HTMLElement): void {
  if (root) chat = root;
  if (S.view !== "talk") return;
  const key = [cfg.base, cfg.key, cfg.agent, S.room].join("\n");
  if (key !== scope) {
    for (const value of receipts.values()) value.node.remove();
    receipts.clear();
    scope = key;
    active = selected = "";
  }
  const id = activeRun();
  const previous = active;
  active = id;
  if (id && id !== previous) selected = "";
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
        if (value.node.previousSibling !== value.anchor) place(run, value);
      } else {
        value.node.remove();
        receipts.delete(run);
        if (selected === run) selected = "";
      }
    }
  });
  paintSide();
  if (previous && previous !== id) void refresh(previous);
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
    value.detail = detail;
    value.rows = steps(detail);
    scroll.preserve(() => place(run, value));
    paintSide();
    if (detail.manifest?.status === "running") dispatchEvent(new CustomEvent("frame-run-detail", { detail }));
  } catch (error) {
    if (scope === ticket.scope && value.reading === ticket && sideEmpty && run === (selected || active) && !value.detail) {
      sideEmpty.textContent = humanError(error).text;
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
