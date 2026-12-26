import { t } from "../../lang/lang";
import { toolSummary } from "../steps";
import { api, cfg } from "./api";

interface Worker { task_id: string; id: string; generation: string; birth: number; role: string; model: string }
interface Ref { sha256: string }
interface Entry {
  seq: number; generation: string; kind: string; tool: string; call_id: string;
  input_ref?: Ref; output_ref?: Ref; outcome?: string;
}
interface Page { events: Entry[]; generation: string; next_offset: number; next_after_seq: number; has_more: boolean }
function element<K extends keyof HTMLElementTagNameMap>(tag: K, cls = "") {
  const node = document.createElement(tag);
  node.className = cls;
  return node;
}
const workerKey = (w: Worker) => JSON.stringify([w.task_id, w.id, w.birth, w.generation]);
const channel = () => [cfg.base, cfg.key, cfg.agent].join("\n");
function url(worker: Worker, path: string, args: Record<string, string>) {
  return "/api/forge/" + path + "?" + new URLSearchParams({task_id: worker.task_id, unit_id: worker.id, ...args});
}

// A view owns its cursor and its DOM. A late page cannot append to a new selection.
function calls(worker: Worker, host: HTMLElement) {
  const root = element("div", "worker-calls activity-steps activity-steps-raw");
  const hint = element("p", "activity-json-note");
  hint.textContent = t("turn_activity.waiting");
  host.replaceChildren(root, hint);
  let offset = 0, seq = 0, pending = false;
  const identity = channel();
  const valid = () => root.isConnected && channel() === identity;
  const open = new Map<string, { el: HTMLDetailsElement; state: HTMLElement; raw: HTMLElement; rows: Entry[] }>();
  function payload(el: HTMLDetailsElement, ref: Ref, label: string) {
    const box = element("div"), button = element("button"), pre = element("pre");
    button.type = "button";
    button.textContent = label;
    let cursor = 0;
    button.onclick = async () => {
      if (!valid() || button.disabled) return;
      button.disabled = true;
      try {
        const part = await api<{text:string;sha256:string;next_offset:number|null}>(url(worker, "payload",
          {sha256: ref.sha256, offset: String(cursor)}));
        if (!valid()) return;
        if (part.sha256 !== ref.sha256 || typeof part.text !== "string") throw Error();
        pre.append(document.createTextNode(part.text));
        if (part.next_offset === null) button.hidden = true;
        else { cursor = part.next_offset; button.textContent = t("turn_activity.more"); }
      } catch {
        if (valid()) button.textContent = t("turn_activity.result_unavailable");
      } finally { button.disabled = false; }
    };
    box.append(button, pre);
    el.append(box);
  }
  function apply(row: Entry) {
    if (row.generation !== worker.generation || !row.call_id) return;
    if (row.kind === "tool_start") {
      const el = element("details"), label = element("summary"), state = element("small"), raw = element("pre");
      state.textContent = t("turn_activity.pending");
      label.append(row.tool + " · ", state);
      el.append(label, raw);
      if (row.input_ref) payload(el, row.input_ref, t("turn_activity.input"));
      root.append(el);
      open.set(row.call_id, {el, state, raw, rows: []});
    }
    const call = open.get(row.call_id);
    if (!call || !["tool_start","tool_dispatch","tool_result","tool_not_admitted"].includes(row.kind)) return;
    call.rows.push(row);
    call.raw.textContent = JSON.stringify(call.rows, null, 2);
    if (row.kind !== "tool_result" && row.kind !== "tool_not_admitted") return;
    const outcome = row.kind === "tool_not_admitted" ? "refused" : row.outcome;
    call.state.textContent = ["confirmed","ok"].includes(outcome || "") ? t("turn_activity.done")
      : toolSummary({tool: row.tool, outcome, status: "received"}).label;
    if (row.output_ref) payload(call.el, row.output_ref, t("turn_activity.output"));
    open.delete(row.call_id);
  }
  return async () => {
    if (pending || !valid()) return;
    pending = true;
    try {
      let page: Page;
      do {
        page = await api<Page>(url(worker, "events", { generation: worker.generation, offset: String(offset),
          after_seq: String(seq), limit: "100" }));
        if (!valid()) return;
        if (page.generation !== worker.generation || !Array.isArray(page.events)
            || page.next_after_seq !== seq + page.events.length || (page.has_more && page.next_offset <= offset)
            || page.events.some((r,i) => r.seq !== seq+i+1)) throw Error();
        for (const row of page.events) apply(row);
        offset = page.next_offset;
        seq = page.next_after_seq;
        hint.hidden = !!root.childElementCount;
        hint.textContent = t("turn_activity.waiting");
      } while (page.has_more);
    } catch {
      if (valid()) { hint.hidden = false; hint.textContent = t("turn_activity.events_error"); }
    } finally { pending = false; }
  };
}

export function workerInspector(host: HTMLElement, main: HTMLElement, empty: HTMLElement) {
  const group = element("section", "active-workers"), title = element("h3");
  const choices = element("div"), detail = element("div"), error = element("p", "activity-json-note");
  title.textContent = t("turn_activity.workers");
  error.classList.add("worker-warning");
  error.hidden = group.hidden = true;
  error.setAttribute("role", "status");
  group.append(title, choices, detail);
  const history = element("details", "activity-json-note worker-archive");
  const caption = element("summary"), explanation = element("p"), paths = element("div");
  history.append(caption, explanation, paths);
  history.hidden = true;
  explanation.textContent = t("turn_activity.archive_explain");
  host.prepend(group, error, history);
  let selected = "", reading: ReturnType<typeof calls> | undefined;
  let generation = 0, timer = 0, expiry = 0, watching = "";
  const buttons = new Map<string, HTMLButtonElement>();
  function choose(worker?: Worker) {
    selected = worker ? workerKey(worker) : "";
    for (const [key, button] of buttons) button.setAttribute("aria-pressed", String(key === selected));
    main.hidden = !!worker;
    empty.hidden = !!worker || !!main.childElementCount;
    detail.replaceChildren();
    reading = worker ? calls(worker, detail) : undefined;
    void reading?.();
  }
  function paint(workers: Worker[], failed: boolean) {
    history.hidden = true;
    error.hidden = !failed;
    if (failed) error.textContent = workers.length ? t("turn_activity.incomplete") : t("turn_activity.unverified");
    const keys = new Set(workers.map(workerKey));
    for (const [key, button] of buttons) {
      if (!keys.has(key)) { button.remove(); buttons.delete(key); }
    }
    if (selected && !keys.has(selected)) choose();
    for (const worker of workers) {
      const key = workerKey(worker);
      let button = buttons.get(key);
      if (!button) {
        button = element("button", "worker-choice");
        button.type = "button";
        button.setAttribute("aria-pressed", "false");
        button.onclick = () => choose(key === selected ? undefined : worker);
        buttons.set(key, button);
        choices.append(button);
      }
      const role = worker.role === "worker" ? t("turn_activity.worker")
        : worker.role === "scout" ? t("turn_activity.scout")
        : (worker.role === "reviewer" || worker.role === "critic") ? t("turn_activity.critic") : worker.role;
      const label = [role, worker.model].filter(Boolean).join(" · ");
      if (button.dataset.label !== label) {
        button.dataset.label = label;
        const id = element("strong"), info = element("span");
        id.textContent = worker.id;
        info.textContent = label;
        button.replaceChildren(id, info);
      }
      button.title = worker.task_id;
    }
    group.hidden = !workers.length;
  }
  async function poll(ticket: number) {
    const valid = () => ticket === generation && watching === channel();
    const started = performance.now();
    try {
      const data = await api<{workers:Worker[]; history?:string[][]; incomplete?:boolean; valid_ms?:number}>("/api/forge/live");
      if (!valid()) return;
      const ttl = Math.min(6000, data.valid_ms ?? 6000) - (performance.now() - started);
      if (!Array.isArray(data.workers) || !(ttl > 0)) throw Error();
      clearTimeout(expiry);
      paint(data.workers, !!data.incomplete);
      if (data.history?.length) {
        caption.textContent = t("turn_activity.archive_count", {count: data.history.length});
        const names = data.history.map(pair => pair.join(" / ")).join("\n");
        if (paths.textContent !== names) paths.textContent = names;
        history.hidden = false;
      }
      void reading?.();
      if (data.workers.length) expiry = window.setTimeout(() => paint([], true), ttl);
    } catch { if (valid()) paint([], true); }
    finally { if (valid()) timer = window.setTimeout(() => void poll(ticket), 1500); }
  }
  function watch(on: boolean) {
    const next = on ? channel() : "";
    if (watching === next) return;
    history.open = false;
    watching = next;
    clearTimeout(timer);
    clearTimeout(expiry);
    ++generation;
    paint([], false);
    if (on) void poll(generation);
  }
  return {watch, selected: () => selected};
}
