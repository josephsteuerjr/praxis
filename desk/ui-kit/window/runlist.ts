import { t as uiText, UiError } from "../../lang/lang";
// Список прогонов с раскрывающимися шагами — общий для «Сейчас» и «Вейков».
// Подпись хода сохраняет исходный повод и автора; ответ доступен внутри хода.
import { api, post } from "./api";
import { esc, fmtDay, fmtTime, humanError } from "./lib";
import { isToday, runTitle, runControlNote } from "../text";
import { stepsHTML, type RunDetail } from "../steps";
import { LEGACY_WINDOW_KEY, S, WINDOW_ROOM, runIsLive, type Run } from "./state";

export const RUN_KIND: Record<string, string> = {
  get chat_turn() { return uiText("ui.ui.kit.window.runlist.8eb484df7b"); },
  get wake() { return uiText("ui.ui.kit.window.runlist.0f3c3b6b95"); },
  get task_window() { return uiText("ui.ui.kit.window.runlist.871470f451"); },
  get moderation() { return uiText("ui.ui.kit.window.runlist.5cb789e9aa"); },
};

/** run_id → слово агента, заметка границы и собеседник (из chat-turns комнат). */
const words = new Map<string, { out: string; note: string; who: string }>();
const wordsLoaded = new Map<string, number>();

export const cleanLabel = (s: string) =>
  s
    .replace(/^\s*…?\s*\[[^\]]{0,200}\]\s*/, "")
    .replace(/^[^:\n]{1,40}:\s*/, "")
    .replace(/[*_`#>]+/g, "")
    .replace(/\s+/g, " ")
    .trim();

export function roomKeyOf(r: Run): string {
  const k = String(r.chat_id ?? "");
  return k === LEGACY_WINDOW_KEY ? WINDOW_ROOM : k;
}

/** Слова агента для подписей: chat-turns комнат последних запусков (не чаще раза в 20 с на комнату). */
export async function loadWords(list: Run[], maxRooms = 6): Promise<void> {
  const keys = [...new Set(list.filter((r) => r.chat_id != null).map(roomKeyOf))].slice(0, maxRooms);
  const now = Date.now();
  await Promise.all(
    keys
      .filter((k) => now - (wordsLoaded.get(k) || 0) > 20_000)
      .map(async (k) => {
        wordsLoaded.set(k, now);
        try {
          const turns = await api<Array<{ run_id: string; out?: string; note?: string; who?: string }>>("/api/chat-turns/" + encodeURIComponent(k) + "?n=60");
          for (const t of turns || []) if (t.run_id) words.set(t.run_id, { out: t.out || "", note: t.note || "", who: t.who || "" });
        } catch {
          // подписи останутся по цели запуска
        }
      }),
  );
}

export function wordOf(runId: string): { out: string; note: string; who: string } | undefined {
  return words.get(runId);
}

/** The backend resolves the actual triggering message, including origin ids. */
export function runLabel(r: Run): string {
  const text = runTitle(r);
  return text || `${RUN_KIND[r.kind] || r.kind} · ${fmtTime(r.created_at)}`;
}

export function runRowHTML(r: Run, opts: { showRoom?: boolean } = {}): string {
  const status = r.terminal_status || r.status || "";
  const dot = runIsLive(r.status, r) ? "live" : status === "failed" ? "failed" : "";
  const who = (words.get(r.id)?.who || "").trim();
  const day = fmtDay(r.created_at);
  const roomTitle = opts.showRoom && r.chat_title ? r.chat_title : "";
  // В личке собеседник и комната — одно имя: не повторять.
  const sub = [RUN_KIND[r.kind] || r.kind, roomTitle, who && who !== roomTitle ? who : ""].filter(Boolean).join(" · ");
  return `<div class="ev ${S.evOpen.has(r.id) ? "open" : ""}" data-ev="${esc(r.id)}">
    <button type="button" class="ev-head" aria-expanded="${S.evOpen.has(r.id)}" aria-controls="run-${esc(r.id)}">
      <span class="ev-title" title="${esc(runTitle(r))}">${esc(runLabel(r))}</span>
      <span class="ev-time">${isToday(r.created_at) ? "" : esc(day) + " "}${fmtTime(r.created_at)}</span>
      <span class="dot ${dot}"></span>
      <span class="ev-chevron" aria-hidden="true">›</span>
    </button>
    ${sub ? `<div class="ev-sub">${esc(sub)}${opts.showRoom && r.chat_id != null && r.chat_title ? uiText("ui.ui.kit.window.runlist.ce30106559", {p0: String(esc(roomKeyOf(r))), p1: String(esc(r.chat_title))}) : ""}</div>` : ""}
    <div class="ev-steps" id="run-${esc(r.id)}" ${S.evOpen.has(r.id) ? "" : "hidden"}></div>
    ${r.status === 'running' ? resetRunHTML(r.id) : ''}
  </div>`;
}

export function resetRunHTML(id: string): string {
  return uiText("ui.ui.kit.window.runlist.ea277d2bbc", {p0: String(esc(id))});
}

export function bindRunReset(box: HTMLElement): void {
  for (const button of box.querySelectorAll<HTMLButtonElement>('[data-reset-run]')) {
    if (button.dataset.bound) continue;
    button.dataset.bound = 'true';
    button.addEventListener('click', async () => {
      const id=button.dataset.resetRun!, receipt=button.parentElement!.querySelector<HTMLElement>('.receipt')!;
      button.disabled=true;receipt.textContent=uiText("ui.ui.kit.window.runlist.8d85809664");
      try {
        const answer=await post<{ok:boolean;confirmed?:boolean;note?:string;display_note?:unknown}>(`/api/run/${encodeURIComponent(id)}/cancel`,{});
        const caption=runControlNote(answer);
        if(!answer.ok){if(caption)throw new UiError(caption);throw Error(answer.note || uiText("ui.ui.kit.window.runlist.cc4265e4d3"));}
        receipt.textContent=caption || answer.note || (answer.confirmed ? uiText("ui.ui.kit.window.runlist.42a576267d") : uiText("ui.ui.kit.window.runlist.1a43bf64c4"));
      } catch(error) { receipt.textContent=humanError(error).text; }
      finally { button.disabled=false; }
    });
  }
}

export async function runDetail(runId: string, fresh = false, current?: () => boolean): Promise<RunDetail | undefined> {
  if (!fresh) {
    const cached = S.evCache.get(runId) as RunDetail | undefined;
    if (cached) return cached;
  }
  const d = await api<RunDetail>("/api/run/" + encodeURIComponent(runId));
  if (!current || current()) S.evCache.set(runId, d);
  return d;
}

/** Оживить раскрывающиеся ходы и ссылки «открыть чат» внутри узла. */
export function bindRuns(box: HTMLElement, _redraw: () => void, openRoom: (key: string, name: string) => void) {
  bindRunReset(box);
  for (const node of box.querySelectorAll<HTMLElement>(".ev[data-ev]")) {
    const id = node.dataset.ev!;
    const head = node.querySelector<HTMLButtonElement>(".ev-head")!;
    const steps = node.querySelector<HTMLElement>(".ev-steps")!;
    let generation = 0;
    const load = () => {
      // An earlier opening may finish after a later one, even for the same row.
      const ticket = ++generation;
      const current = () => ticket === generation && steps.isConnected && !steps.hidden;
      steps.innerHTML = uiText("ui.ui.kit.window.runlist.45f2d8405e");
      void runDetail(id, false, current).then(
        (d) => {
          if (current()) steps.innerHTML = d ? stepsHTML(d) : uiText("ui.ui.kit.window.runlist.aca03f4417");
        },
        (e) => {
          if (current()) steps.innerHTML = uiText("ui.ui.kit.window.runlist.0c7b96ae7e", {p0: String(esc(humanError(e).text))});
        },
      );
    };
    head.addEventListener("click", () => {
      const open = !S.evOpen.has(id);
      if (open) S.evOpen.add(id); else S.evOpen.delete(id);
      node.classList.toggle("open", open);
      head.setAttribute("aria-expanded", String(open));
      steps.hidden = !open;
      if (open) load();
      else steps.replaceChildren();
    });
    if (S.evOpen.has(id)) load();
  }
  for (const a of box.querySelectorAll<HTMLElement>("[data-room]")) {
    a.addEventListener("click", (e) => {
      e.preventDefault();
      openRoom(a.dataset.room!, a.dataset.roomName || a.dataset.room!);
    });
  }
}
