// «Файлы»: её память и навыки — заметки, дневник, душа, работа, желания.
// Читает и правит по её же правилам: только её группы, только маркдаун, и если файл
// изменился, пока он был открыт, — окно не перезапишет чужую правку, а скажет об этом.
// Слева — дерево свёрнутыми папками: открыта только ветка открытого файла, остальное
// разворачивается щелчком и запоминается; с текстом в поиске список снова плоский.
import { esc, md } from "../../../ui-kit/text";
import { toast } from "../../../ui-kit/dom";
import { ApiError, api, bytes, el, listToggle, post, why, type Dispose } from "../core";

interface Entry { path: string; name: string; size: number; mtime: number; readonly: boolean }
interface Group { group: string; root: string; total: number; files: Entry[] }
interface Doc { path?: string; text?: string; mtime_ns?: string; size?: number; readonly?: boolean; error?: string; code?: string }
interface Folder { name: string; key: string; folders: Folder[]; files: Entry[]; newest: number; count: number }

const FOLDERS = "praxis.window.fileFolders";    // какие папки владелец открыл и закрыл сам
const LAST = "praxis.window.file";              // последний открытый файл
const MONTH = /^(\d{4})-(\d{2})-\d{2}/;
const MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"];

let refreshed = 0;                          // когда дерево читалось в последний раз
let reread: (() => void) | null = null;     // перечитать дерево в фоне, не трогая открытый файл

function readJSON(key: string): unknown {
  try { return JSON.parse(localStorage.getItem(key) || "null"); } catch { return null; }
}

/** Какие папки владелец открывал или закрывал сам: папка → открыта ли. */
function readChoices(): Record<string, boolean> {
  const value = readJSON(FOLDERS);
  return value && typeof value === "object" && !Array.isArray(value)
    ? Object.fromEntries(Object.entries(value).filter(([, open]) => typeof open === "boolean")) : {};
}

const folder = (name: string, key: string): Folder => ({ name, key, folders: [], files: [], newest: 0, count: 0 });

/** Дерево одной группы по путям её файлов: папка — часть пути до имени файла. */
function build(group: Group): Folder {
  const root = folder(group.group, group.root);
  const at = (parent: Folder, name: string, key = parent.key + "/" + name): Folder => {
    let found = parent.folders.find((item) => item.key === key);
    if (!found) { found = folder(name, key); parent.folders.push(found); }
    return found;
  };
  const add = (here: Folder, file: Entry) => { here.files.push(file); here.newest = Math.max(here.newest, file.mtime); };
  for (const file of group.files) {
    const parts = file.name.split("/");
    let here = root;
    for (const part of parts.slice(0, -1)) here = at(here, part);
    add(here, file);
  }
  // Папка со сплошными датами (дневник) раскладывается по месяцам — иначе это одна длинная лента.
  // Месяц внутри месяца не раскладывается: тут даты уже одного месяца.
  const byMonths = (node: Folder) => {
    const latest = node.files.slice().sort((a, b) => b.mtime - a.mtime);
    const dates = latest.map((file) => MONTH.exec(file.name.split("/").pop() || ""));
    const months = new Set(dates.map((match) => (match ? `${match[1]}-${match[2]}` : "")));
    if (latest.length <= 12 || months.has("") || months.size < 2) return;
    node.files = [];
    node.folders = [];
    latest.forEach((file, index) => {
      const match = dates[index]!;
      const month = at(node, `${MONTHS[Number(match[2]) - 1]} ${match[1]}`, `${node.key}/${match[1]}-${match[2]}`);
      add(month, file);
    });
  };
  const finish = (node: Folder): number => {
    byMonths(node);
    node.folders.sort((a, b) => b.newest - a.newest);
    node.count = node.files.length + node.folders.reduce((total, child) => total + finish(child), 0);
    return node.count;
  };
  finish(root);
  return root;
}

/** Папки, внутри которых лежит файл, — от корня группы к нему. Null, если файла в этом дереве нет. */
function chain(node: Folder, target: string): string[] | null {
  const walk = (here: Folder, trail: string[]): string[] | null => {
    if (here.files.some((file) => file.path === target)) return trail;
    for (const child of here.folders) {
      const found = walk(child, [...trail, child.key]);
      if (found) return found;
    }
    return null;
  };
  return walk(node, [node.key]);
}

/** «Файлы» показаны снова: дерево постарело — перечитывается в фоне, прежнее остаётся на месте,
 *  открытый файл и его позиция не трогаются. */
export function wake(): void {
  if (reread && Date.now() - refreshed > 3 * 60_000) reread();
}

export function mount(root: HTMLElement): Dispose | undefined {
  root.classList.add("files");
  const search = el("input", "chat-search");
  search.type = "search";
  search.placeholder = "Найти файл";
  search.autocomplete = "off";
  search.setAttribute("aria-label", "Найти файл");
  const tree = el("nav", "file-tree");
  tree.setAttribute("aria-label", "Её файлы");
  tree.append(el("div", "muted", "Читаю её файлы — канал обходит все заметки, это занимает несколько секунд…"));
  const side = el("aside", "file-side");
  side.append(search, tree);
  const columns = el("div", "file-columns");
  // Дерево файлов сворачивается кнопкой; открытый файл остаётся открытым.
  const listButton = listToggle("praxis.window.fileTree", "дерево файлов", columns);
  const path = el("h2", "file-path");
  const meta = el("p", "muted file-meta");
  const headMain = el("div", "file-head-main");
  headMain.append(path, meta);
  const bar = el("div", "file-bar");
  const status = el("span", "receipt");
  const heading = el("header", "file-head");
  heading.append(listButton, headMain, bar);
  const body = el("div", "file-body");
  const reader = el("section", "file-reader");
  reader.append(heading, body);
  columns.append(side, reader);
  root.append(columns);

  const edit = el("button", "btn", "Править");
  const save = el("button", "btn btn-primary", "Сохранить");
  const cancel = el("button", "btn btn-quiet", "Отмена");
  for (const item of [edit, save, cancel]) item.type = "button";
  edit.hidden = true;
  save.hidden = cancel.hidden = true;

  let groups: Group[] = [];
  let trees = new Map<string, Folder>();
  let choices = readChoices();
  let current = "";
  let doc: Doc | null = null;
  let draft: string | null = null;      // текст правки, пока она не сохранена или не отменена
  let alive = true;
  let version = 0;

  const remember = (key: string, open: boolean) => {
    choices[key] = open;
    try { localStorage.setItem(FOLDERS, JSON.stringify(choices)); } catch { /* не запомнится */ }
  };

  function fileButton(file: Entry): HTMLButtonElement {
    const button = el("button", "file" + (file.readonly ? " readonly" : "") + (file.path === current ? " chosen" : ""));
    button.type = "button";
    button.title = file.path;
    const label = file.name.split("/").pop() || file.name;
    const changed = file.mtime ? new Date(file.mtime * 1000).toLocaleDateString("ru-RU", { day: "numeric", month: "short" }) : "";
    // Дневник называется датой: второй раз та же дата справа ни к чему
    const when = changed && !MONTH.test(label) ? `<span class="file-when">${esc(changed)}</span>` : "";
    button.innerHTML = `<span class="file-name">${esc(label)}</span>${when}`;
    button.addEventListener("click", () => void open(file.path));
    return button;
  }

  /** Папка со всем содержимым. Открыта, если её открыл владелец или в ней лежит открытый файл;
   *  свёрнутая папка с открытым файлом помечена точкой. */
  function folderNode(node: Folder, depth: number, onPath: Set<string>, shown = node.count): HTMLElement {
    const details = el("details", "file-group" + (onPath.has(node.key) ? " has-current" : ""));
    details.dataset.key = node.key;
    details.style.setProperty("--depth", String(depth));
    const summary = el("summary");
    summary.innerHTML = `<span class="file-folder-name">${esc(node.name)}</span><span class="n">${shown.toLocaleString("ru-RU")}</span>`;
    details.append(summary, ...node.folders.map((child) => folderNode(child, depth + 1, onPath)), ...node.files.map(fileButton));
    if (choices[node.key] ?? onPath.has(node.key)) details.open = true;
    // Запоминается только щелчок владельца, а не то, что раскрылось само из-за открытого файла.
    summary.addEventListener("click", () => window.setTimeout(() => remember(node.key, details.open), 0));
    return details;
  }

  /** Поиск: плоский список совпадений по группам, с путём до файла — ему всё равно, что свёрнуто. */
  function paintMatches(filter: string): void {
    const nodes: HTMLElement[] = [];
    for (const group of groups) {
      const hits = group.files.filter((file) => file.path.toLocaleLowerCase("ru").includes(filter));
      if (!hits.length) continue;
      nodes.push(el("div", "file-caption", `${group.group} · ${hits.length}`));
      for (const file of hits) {
        const button = fileButton(file);
        const cut = file.name.lastIndexOf("/");
        if (cut > 0) button.append(el("span", "file-where", file.name.slice(0, cut) + "/"));
        nodes.push(button);
      }
    }
    tree.replaceChildren(...(nodes.length ? nodes : [el("div", "empty", "Ничего не нашлось.")]));
  }

  function paintTree() {
    const filter = search.value.trim().toLocaleLowerCase("ru");
    if (!groups.length) { tree.replaceChildren(el("div", "empty", "Файлы не прочитались.")); return; }
    if (filter) { paintMatches(filter); return; }
    const onPath = new Set<string>();
    if (current) for (const treeRoot of trees.values()) { const trail = chain(treeRoot, current); if (trail) trail.forEach((key) => onPath.add(key)); }
    const nodes: HTMLElement[] = [];
    for (const group of groups) {
      const treeRoot = trees.get(group.root)!;
      const total = Number(group.total) || group.files.length;
      // Группа из одного файла — без лишнего разворота: подпись и сам файл.
      if (total === 1 && group.files.length === 1) { nodes.push(el("div", "file-caption", group.group), fileButton(group.files[0])); continue; }
      nodes.push(folderNode(treeRoot, 0, onPath, total));
    }
    tree.replaceChildren(...nodes);
  }

  function paint() {
    bar.replaceChildren();
    status.textContent = "";
    status.className = "receipt";
    body.replaceChildren();
    if (!doc) return;
    path.textContent = doc.path || "";
    if (doc.error) { meta.textContent = ""; body.append(el("div", "empty", doc.error)); return; }
    const changed = Number(doc.mtime_ns) ? new Date(Number(doc.mtime_ns) / 1e6) : null;
    meta.textContent = [bytes(doc.size),
      changed && !Number.isNaN(changed.getTime()) ? `изменён ${changed.toLocaleString("ru-RU", { day: "numeric", month: "long", hour: "2-digit", minute: "2-digit" })}` : "",
      doc.readonly ? "только чтение: файл подписан агентом" : ""].filter(Boolean).join(" · ");
    if (draft !== null) {
      const area = document.createElement("textarea");
      area.className = "file-edit mono";
      area.spellcheck = false;
      area.value = draft;
      area.setAttribute("aria-label", `Правка ${doc.path}`);
      area.addEventListener("input", () => { draft = area.value; });
      body.append(area);
      bar.append(save, cancel, status);
      area.focus();
      return;
    }
    const paper = el("article", "card md file-paper");
    paper.innerHTML = md(doc.text || "");
    body.append(paper);
    edit.hidden = !!doc.readonly;
    bar.append(edit);
  }

  async function open(target: string) {
    if (draft !== null && !window.confirm("Правка не сохранена. Открыть другой файл и потерять её?")) return;
    draft = null;
    current = target;
    try { localStorage.setItem(LAST, target); } catch { /* не запомнится */ }
    const mine = ++version;
    doc = null;
    path.textContent = target;
    meta.textContent = "Читаю…";
    paintTree();
    paint();
    try {
      const value = await api<Doc>(`/api/md?path=${encodeURIComponent(target)}`);
      if (alive && mine === version) { doc = value; paint(); }
    } catch (error) {
      if (alive && mine === version) { doc = { path: target, error: why(error) }; paint(); }
    }
  }

  edit.addEventListener("click", () => { if (doc && !doc.readonly && !doc.error) { draft = doc.text || ""; paint(); } });
  cancel.addEventListener("click", () => { draft = null; paint(); });
  save.addEventListener("click", async () => {
    if (draft === null || !doc?.path) return;
    const text = draft;
    save.disabled = true;
    try {
      const saved = await post<Doc>("/api/md", { path: doc.path, text, mtime_ns: doc.mtime_ns });
      draft = null;
      doc = { ...doc, ...saved, text, error: undefined };
      paint();
      toast("Сохранено.");
      void loadTree();
    } catch (error) {
      // 409: она успела поправить файл своей рукой — правка владельца остаётся в поле.
      status.textContent = error instanceof ApiError && error.status === 409
        ? "Файл изменился, пока он был открыт. Правка осталась в поле: откройте файл заново и перенесите её."
        : why(error);
      status.className = "receipt err";
    } finally {
      save.disabled = false;
    }
  });
  search.addEventListener("input", paintTree);
  // Список открыли кнопкой — искать по нему можно сразу.
  listButton.addEventListener("click", () => { if (!columns.classList.contains("no-list")) search.focus({ preventScroll: true }); });

  async function loadTree() {
    try {
      groups = await api<Group[]>("/api/md-tree");
      trees = new Map(groups.map((group) => [group.root, build(group)]));
      refreshed = Date.now();
      if (alive) paintTree();
    } catch { /* дерево останется прежним; его обновит следующее открытие файла */ }
  }
  reread = () => void loadTree();

  void loadTree().then(() => {
    if (!alive) return;
    // Сначала — тот файл, что был открыт в прошлый раз, если он ещё в дереве; иначе самый свежий.
    const last = readJSON(LAST);
    const known = (pathName: unknown): pathName is string => typeof pathName === "string" && groups.some((group) => group.files.some((file) => file.path === pathName));
    const first = known(last) ? last : groups[0]?.files[0]?.path;
    if (first) void open(first);
  });
  return () => { alive = false; version++; };
}
