import { api, el } from "../core";
import { btn, caption as t, glyph, labelFor, places, recall, shortcuts, store, type Icon } from "../library";
import { reader } from "./reader";

interface Entry { path: string; kind: "folder" | "text" | "image" | "other" | "locked"; mtime?: number }
interface Listing { items: Entry[]; total: number }
const parent = (path: string) => path.split("/").slice(0, -1).join("/");
const date = (seconds: number) => new Date(seconds * 1000).toLocaleDateString("ru-RU", { day: "numeric", month: "short" });

let active: { wake(): void; sleep(): void; navigate(path:string): void } | undefined;
export function wake() { active?.wake(); }
export function sleep() { active?.sleep(); }
export function focus(intent: unknown) { if (typeof intent === "string") active?.navigate(intent); }

export function mount(root: HTMLElement) {
  const pane = el("div", "library-pane");
  const aside = el("aside", "explorer");
  const files = el("nav", "entries");
  const count = el("span", "entry-count");
  const title = el("h2", "folder-title");
  const crumbs = el("div", "crumbs");
  const search = el("input");
  search.type = "search";
  search.autocomplete = "off";
  search.placeholder = t("findfile");
  search.setAttribute("aria-label", search.placeholder);
  const searchWrap = el("div", "file-query");
  searchWrap.innerHTML = glyph("find");
  searchWrap.append(search);
  const back = btn(t("back"), "back", () => move(-1));
  const forward = btn(t("forward"), "forward", () => move(1));
  const up = btn(t("up"), "up", () => navigate(parent(dir)));
  const refresh = btn(t("refresh"), "refresh", () => void load());
  const sort = btn(t("date"), "sort", () => { newest = !newest; store("newest", newest); void load(); });
  const deepButton = btn(t("deep"), "find", () => { deep = !deep; void load(); }, true);
  deepButton.title = t("deephint");
  const folder = el("div", "explorer-folder");
  folder.append(title, count, sort);
  const nav = el("div", "explorer-nav");
  const dismiss = btn(t("close"),"close",()=>showList(false));
  dismiss.classList.add("dismiss-list");
  nav.append(back, forward, up, crumbs, refresh, dismiss);
  const handle = el("div", "size-handle");
  handle.tabIndex = 0;
  handle.setAttribute("role", "separator");
  handle.setAttribute("aria-orientation","vertical");
  handle.setAttribute("aria-label",t("layout"));
  aside.append(nav, folder, searchWrap, deepButton, files, handle);
  pane.append(aside);
  root.append(pane);

  let dir = recall("directory", "");
  let newest = recall("newest", false);
  let deep = false;
  let history = [dir], index = 0;
  let entries: Entry[] = [];
  let controller: AbortController | undefined;
  let loaded = 0, timer = 0;
  const compact = () => pane.clientWidth < 900;
  const special = () => dir === places.favorites || dir === places.recent;
  const showList = (show: boolean) => {
    pane.classList.toggle("list-hidden", !show);
    aside.inert = !show;
    toggle.setAttribute("aria-pressed", String(show));
  };
  const toggle = btn(t("shelf"),"shelf", () => {
    showList(pane.classList.contains("list-hidden"));
    if (!aside.inert) search.focus();
  });
  const book = reader(pane, toggle, navigate, (path, opened) => {
    if (!path) showList(true);
    else if (opened && compact()) showList(false);
    if (special()) void load();
    else select(path);
  });

  pane.addEventListener("pointerdown", e => {
    if (pane.clientWidth < 730 && !aside.inert && !aside.contains(e.target as Node) && !toggle.contains(e.target as Node)) showList(false);
  });
  let width = recall("listWidth", 306);
  function resize(px: number) {
    width = Math.round(Math.max(228, Math.min(500, px)));
    pane.style.setProperty("--list-width", width + "px");
    handle.setAttribute("aria-valuenow",String(width));
  }
  resize(width);
  handle.onpointerdown = e => { e.preventDefault(); handle.setPointerCapture(e.pointerId); };
  handle.onpointermove = e => { if (handle.hasPointerCapture(e.pointerId)) resize(e.clientX - pane.getBoundingClientRect().left); };
  handle.onlostpointercapture = () => store("listWidth", width);
  handle.ondblclick = () => { resize(306); store("listWidth", width); };
  handle.onkeydown = e => {
    if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      e.preventDefault(); resize(width + (e.key === "ArrowLeft" ? -12 : 12)); store("listWidth", width);
    }
  };

  function syncNav() {
    for (const item of document.querySelectorAll<HTMLElement>("#rail-library [data-dir]")) {
      const key = shortcuts.filter(k => dir === places[k] || dir.startsWith(places[k]+"/")).at(-1) ?? "all";
      item.setAttribute("aria-current", !root.hidden && item.dataset.dir === places[key] ? "page" : "false");
    }
    back.disabled = index === 0;
    forward.disabled = index >= history.length - 1;
    up.disabled = !dir;
    title.textContent = labelFor(dir);
    title.title = dir;
    crumbs.replaceChildren();
    if (dir && !special()) {
      const parts = dir.split("/");
      for (let i = 0; i < parts.length; i++) {
        const path = parts.slice(0,i+1).join("/");
        if (i) crumbs.append(el("span","","/"));
        crumbs.append(btn(parts[i], undefined, () => navigate(path)));
      }
      crumbs.scrollLeft = crumbs.scrollWidth;
    }
    sort.hidden = special();
    sort.title = t(newest ? "name" : "date");
    sort.setAttribute("aria-label",sort.title);
    sort.setAttribute("aria-pressed",String(newest));
    deepButton.hidden = special() || search.value.trim().length < 2;
    deepButton.setAttribute("aria-pressed",String(deep));
  }
  function select(path: string) {
    for (const row of files.querySelectorAll<HTMLElement>(".entry")) {
      row.setAttribute("aria-current", String(row.dataset.path === path));
    }
  }
  function row(file: Entry) {
    const icon: Icon = file.kind === "folder" ? "all" : file.kind === "other" ? "text" :
      file.kind === "text" && file.path.startsWith("memory/people/") ? "people" : file.kind;
    const button = btn(file.path, icon, () => {
      if (file.kind === "folder") navigate(file.path);
      else void book.open(file.path, file.kind === "other");
    });
    button.classList.add("entry");
    button.dataset.path = file.path;
    button.dataset.kind = file.kind;
    const name = file.path==="memory/notes/events.jsonl" ? t("notes")+" · events.jsonl" : file.path.split("/").pop()!;
    const text = el("span","entry-text",name);
    if (special() || deep) text.append(el("small","",parent(file.path)));
    button.append(text);
    if (file.kind === "folder") button.insertAdjacentHTML("beforeend",glyph("forward"));
    else if (file.kind === "locked") {
      button.disabled = true; button.title = t("blocked");
    } else if (file.mtime) button.append(el("time","",date(file.mtime)));
    return button;
  }
  async function load(append = false) {
    clearTimeout(timer);
    controller?.abort();
    const mine = controller = new AbortController();
    const q = search.value.trim();
    syncNav();
    if (!append) {
      count.textContent = "";
      entries = [];
      files.replaceChildren(el("p","list-notice",t("load")));
      files.scrollTop = 0;
    } else files.querySelector(".load-next")?.remove();
    try {
      let result: Listing;
      if (special()) {
        const items = book.paths(dir === places.favorites).filter(path => path.toLowerCase().includes(q.toLowerCase()))
          .map(path => ({ path, kind: "text" as const }));
        result = { items, total: items.length };
      } else {
        const params = new URLSearchParams({path:dir, q, order:newest ? "date" : "name", deep: deep ? "1" : "0", offset:String(entries.length)});
        result = await api<Listing>("/api/window/files?" + params, mine.signal);
      }
      if (mine.signal.aborted) return;
      loaded = Date.now();
      entries.push(...result.items);
      count.textContent = result.total.toLocaleString("ru-RU");
      if (!append) files.replaceChildren();
      files.append(...result.items.map(row));
      select(book.path());
      if (entries.length < result.total) {
        const more = btn(t("next")+" · "+(result.total-entries.length),undefined,() => void load(true));
        more.classList.add("load-next");
        files.append(more);
      }
      if (!entries.length) files.append(el("p","list-notice",q ? t("noresults") : dir === places.favorites ? t("tip") : special() ? t("none") : t("empty")));
    } catch {
      if (mine.signal.aborted) return;
      if (!append) files.replaceChildren();
      files.append(el("p","list-notice",t("unavailable")),btn(t("again"),"refresh",() => void load(),true));
    } finally {
      if (mine===controller) controller=undefined;
    }
  }
  function navigate(path: string, record = true) {
    book.exitFocus();
    showList(true);
    if (record && path !== dir) { history = history.slice(0,index+1); index = history.push(path)-1; }
    dir = path; store("directory",dir);
    search.value = ""; deep = false;
    void load();
  }
  function move(delta:number) {
    if (history[index+delta] !== undefined) navigate(history[index+=delta],false);
  }
  search.oninput = () => {
    clearTimeout(timer);
    controller?.abort(); deep = false; syncNav();
    timer = window.setTimeout(() => void load(), 180);
  };
  search.onkeydown = e => {
    if (e.key === "Enter" && !deepButton.hidden) deepButton.click();
    if (e.key === "Escape" && !search.value && compact() && book.path()) showList(false);
  };
  document.addEventListener("keydown",e => {
    if (root.hidden) return;
    if (e.ctrlKey && e.code === "KeyK") { e.preventDefault(); book.exitFocus(); showList(true); search.select(); }
    if (e.altKey && e.code === "ArrowUp" && dir) { e.preventDefault(); up.click(); }
  });
  active = {
    wake() {
      syncNav();
      if (Date.now()-loaded > 180000 && !controller) void load();
      if (!book.started) book.start();
    },
    sleep() { book.exitFocus(); },
    navigate,
  };
  // The file view is deliberately lazy. No dossier contents are read on background warm-up.
}
