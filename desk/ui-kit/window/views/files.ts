import { t as uiText } from "../../../lang/lang";
// Файлы: память агента как она есть — маркдауны по группам, чтение справа.
import { ApiError, api, post } from "../api";
import { bindFail, esc, failHTML, fmtAge, humanError, md, q, safeRender, toast } from "../lib";
import * as scroll from "../scroll";
import { S } from "../state";

interface Group {
  group: string;
  root: string;
  // Настоящее число файлов в группе: список обрезан двумя сотнями, и «200»
  // выдавалось за размер памяти агента. Труба отдаёт total (deskd/readers.py).
  total?: number;
  files: Array<{ path: string; name: string; mtime: number; readonly?: boolean }>;
}

/** Ответ GET /api/md. `mtime_ns` — отпечаток прочитанного, `readonly` — приговор трубы. */
interface Doc {
  error?: string;
  code?: string;
  text?: string;
  // Хвост сверхкрупного файла: правка из окна запрещена (иначе сохранение
  // стёрло бы начало файла — окно видело только конец).
  tail?: boolean;
  tail_note?: string;
  // СТРОКА, а не число: st_mtime_ns ~1.79e18 больше Number.MAX_SAFE_INTEGER, и
  // JSON.parse округляет его до ближайшего double (…380500 → …380400). Число,
  // отправленное обратно, не совпало бы само с собой — сверка на трубе давала
  // бы конфликт на каждое сохранение. Старая труба ещё шлёт число: такой
  // отпечаток мы не отправляем вовсе (он заведомо испорчен), и запись идёт
  // по-старому, под защитой копии .bak.
  mtime_ns?: string | number;
  readonly?: boolean;
}

/** Отпечаток, который можно вернуть трубе без потери точности. */
function exactStamp(v: unknown): string | undefined {
  return typeof v === "string" && /^\d+$/.test(v) ? v : undefined;
}

/**
 * Парковка чтения: позиция КАЖДОГО файла переживает уход из раздела и возврат.
 *
 * Живой случай 01.10 (скриншот владельца): раздел восстанавливает сохранённый
 * scrollTop в момент показа — а дерево и документ грузятся асинхронно ПОСЛЕ, и
 * позиция клампится в верх; длинный файл приходится искать заново. Лечится
 * повторным применением ПОСЛЕ рендера документа, по кадру.
 */
const mdScroll: Record<string, number> = {};
let parkingWatched = false;

function watchParking(): void {
  if (parkingWatched) return;
  parkingWatched = true;
  document.getElementById("view")?.addEventListener(
    "scroll",
    () => {
      const el = document.getElementById("view");
      if (S.view === "files" && S.mdSel && el) mdScroll[S.mdSel] = el.scrollTop;
    },
    { passive: true });
}

function parkAfterRender(path: string): void {
  const want = mdScroll[path] ?? 0;
  requestAnimationFrame(() => {
    const sc = scroll.view();
    if (sc) sc.scrollTo(want, false);
    else document.getElementById("view")?.scrollTo({ top: want });
  });
}

/** Последнее дерево файлов: по нему ищем прошлые версии души. */
let lastGroups: Group[] = [];
const documentReads = new WeakMap<HTMLElement, object>();
const skillSelections = new WeakMap<HTMLElement, string>();
const SKILLS_ROOT = "soul/skills/";

/**
 * Где лежат ПРОШЛЫЕ версии живого файла души.
 *
 * Правку своей конституции агент применяет сразу и ни с кем не согласует
 * (live/identity.py: «Применяется сразу; согласования нет»), а окно про это
 * молчало: «Журнал» показывает только ошибки модели и пропуски восприятия,
 * «Файлы» — текст без единой пометки. Единственным тормозом на мгновенное
 * изменение зоны K оставалась норма в самом тексте — то есть ровно то, во что
 * бьёт инъекция. Откат существует (история версий настоящая), но только если
 * заметить. Здесь мы делаем факт правки видимым.
 */
function historyOf(path: string): { dir: string; head: string } | null {
  if (path === "soul/SOUL.md") return { dir: "soul/archive/", head: "SOUL_v" };
  if (path === "soul/VOICE.md") return { dir: "soul/archive/", head: "VOICE_v" };
  if (path === "soul/self/CURRENT.md") return { dir: "soul/self/history/", head: "" };
  return null;
}

/** Самая свежая прошлая версия из дерева — она же текст ДО последней правки. */
function prevVersion(path: string): { path: string; mtime: number } | null {
  const where = historyOf(path);
  if (!where) return null;
  let best: { path: string; mtime: number } | null = null;
  for (const g of lastGroups) {
    for (const f of g.files) {
      if (!f.path.startsWith(where.dir)) continue;
      const tail = f.path.slice(where.dir.length);
      if (!tail.startsWith(where.head) || tail.includes("/")) continue;
      if (!best || f.mtime > best.mtime) best = { path: f.path, mtime: f.mtime };
    }
  }
  return best;
}

/** Причина и автор правки из служебной первой строки архивной версии. */
function versionMeta(text: string): { reason: string; by: string; version: string } {
  const line = text.split("\n", 1)[0] || "";
  const open = line.indexOf("{");
  const close = line.lastIndexOf("}");
  if (!line.startsWith("<!--") || open < 0 || close < open) return { reason: "", by: "", version: "" };
  try {
    const m = JSON.parse(line.slice(open, close + 1)) as Record<string, unknown>;
    return {
      reason: String(m.reason || ""),
      by: String(m.by || ""),
      version: String(m.version ?? m.revision ?? ""),
    };
  } catch {
    return { reason: "", by: "", version: "" };
  }
}

/** Служебную первую строку в дифф не тащим — она не часть документа. */
function stripMeta(text: string): string {
  const nl = text.indexOf("\n");
  return text.startsWith("<!--") && nl > 0 ? text.slice(nl + 1) : text;
}

/**
 * Изменившийся участок: общее начало и общий хвост отбрасываем, остальное
 * показываем как «было/стало». Не построчный LCS — но и не враньё: участок
 * назван участком, и внутри него видно обе редакции целиком.
 */
function diffHTML(before: string, after: string): string {
  const a = stripMeta(before).split("\n");
  const b = after.split("\n");
  let head = 0;
  while (head < a.length && head < b.length && a[head] === b[head]) head++;
  let tail = 0;
  while (tail < a.length - head && tail < b.length - head && a[a.length - 1 - tail] === b[b.length - 1 - tail]) tail++;
  const gone = a.slice(head, a.length - tail);
  const came = b.slice(head, b.length - tail);
  if (!gone.length && !came.length) return uiText("ui.ui.kit.window.views.files.086b1ae76f");
  const cap = 200;
  const block = (rows: string[], cls: string, sign: string) =>
    rows
      .slice(0, cap)
      .map((r) => `<div class="${cls}">${esc(sign + r)}</div>`)
      .join("") + (rows.length > cap ? uiText("ui.ui.kit.window.views.files.423aa8a664", {p0: String(rows.length - cap)}) : "");
  return uiText("ui.ui.kit.window.views.files.73b8b74167", {p0: String(head + 1), p1: String(block(gone, "diff-gone", "− ")), p2: String(block(came, "diff-came", "+ "))});
}

interface FolderNode {
  folders: Map<string, FolderNode>;
  files: Group["files"];
}

function folderCount(node: FolderNode): number {
  return node.files.length + [...node.folders.values()].reduce((sum, child) => sum + folderCount(child), 0);
}

function folderHTML(name: string, node: FolderNode, path: string, depth: number, selected: string): string {
  const open = selected.startsWith(path);
  const children = [...node.folders.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([childName, child]) => {
    const childPath = path + childName + "/";
    return folderHTML(childName, child, childPath, depth + 1, selected);
  }).join("");
  const files = node.files.map(f => {
    const leaf = f.name.split("/").pop() || f.name;
    return `<div class="item file-leaf" role="button" tabindex="0" aria-current="${f.path === selected}" data-path="${esc(f.path)}" title="${esc(f.path)}" style="--depth:${depth}"><span>${esc(leaf)}${f.readonly ? uiText("ui.ui.kit.window.views.files.ae43390f9f") : ""}</span><span class="n">${fmtAge(f.mtime)}</span></div>`;
  }).join("");
  return `<details class="file-folder" ${open ? "open" : ""} style="--depth:${depth}"><summary><span class="file-folder-name">${esc(name)}</span><span class="n">${folderCount(node)}</span></summary><div class="file-children">${children}${files}</div></details>`;
}

function fileTreeHTML(groups: Group[], selected = S.mdSel): string {
  return groups.map((g, i) => {
    const shown = g.files.length;
    const total = typeof g.total === "number" ? g.total : shown;
    const count = total > shown ? uiText("ui.ui.kit.window.views.files.872e50273d", {p0: String(shown), p1: String(total)}) : String(shown);
    const root: FolderNode = { folders: new Map(), files: [] };
    for (const file of g.files) {
      const parts = file.name.split("/").filter(Boolean);
      const leaf = parts.pop();
      if (!leaf) { root.files.push(file); continue; }
      let current = root;
      for (const part of parts) {
        if (!current.folders.has(part)) current.folders.set(part, { folders: new Map(), files: [] });
        current = current.folders.get(part)!;
      }
      current.files.push(file);
    }
    const folders = [...root.folders.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([name, node]) =>
      folderHTML(name, node, g.root.replace(/\/?$/, "/") + name + "/", 1, selected)).join("");
    const rootFiles = root.files.map(f => {
      const leaf = f.name.split("/").pop() || f.name;
      return `<div class="item file-leaf" role="button" tabindex="0" aria-current="${f.path === selected}" data-path="${esc(f.path)}" title="${esc(f.path)}" style="--depth:1"><span>${esc(leaf)}${f.readonly ? uiText("ui.ui.kit.window.views.files.ae43390f9f") : ""}</span><span class="n">${fmtAge(f.mtime)}</span></div>`;
    }).join("");
    return `<details class="fold file-tree-root" ${i === 0 || selected.startsWith(g.root) ? "open" : ""}><summary><b>${esc(g.group)}</b><span class="muted">${esc(count)}</span></summary><div class="fold-body">${total > shown ? uiText("ui.ui.kit.window.views.files.a6b3be9114", {p0: String(shown), p1: String(total)}) : ""}${folders}${rootFiles}</div></details>`;
  }).join("");
}

export async function renderSide(container: HTMLElement): Promise<void> {
  const tree = document.createElement("div");
  tree.className = "side-file-tree";
  const reading = document.createElement("div");
  const back = document.createElement("button");
  back.type = "button";
  back.className = "side-file-back";
  back.textContent = uiText("turn_activity.back_to_files");
  const main = document.createElement("div");
  main.id = "md-main";
  reading.hidden = true;
  reading.append(back, main);
  container.replaceChildren(tree, reading);
  const groups = await api<Group[]>("/api/md-tree");
  if (!tree.isConnected) return;
  lastGroups = groups;
  tree.innerHTML = groups.length ? fileTreeHTML(groups) : uiText("ui.ui.kit.window.views.files.e09774d280");
  let selected: HTMLElement | undefined;
  const panel = container.closest("#panel");
  let position = 0;
  back.addEventListener("click", () => {
    reading.hidden = true;
    tree.hidden = false;
    if (panel) panel.scrollTop = position;
    selected?.focus({ preventScroll: true });
  });
  for (const leaf of tree.querySelectorAll<HTMLElement>("[data-path]")) {
    leaf.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); leaf.click(); }
    });
    leaf.addEventListener("click", () => {
      selected = leaf;
      position = panel?.scrollTop || 0;
      tree.hidden = true;
      reading.hidden = false;
      if (panel) panel.scrollTop = 0;
      back.focus({ preventScroll: true });
      safeRender(main, () => open(container, leaf.dataset.path!, true));
    });
  }
}

export async function render(container: HTMLElement, options: { tree?: boolean; skills?: boolean } = {}): Promise<void> {
  if (!options.skills) watchParking();
  // Отказ дерева — словами и с повтором, а не тихой пустотой: молчаливое
  // «Файлов пока нет» при мёртвом канале выглядело потерей памяти агента
  // (живой случай 06.10: «опять не открываются маркдауны»).
  let groups: Group[];
  try {
    groups = await api<Group[]>(options.skills ? "/api/md-tree?scope=skills" : "/api/md-tree");
  } catch (e) {
    container.innerHTML = "";
    const fail = document.createElement("div");
    fail.className = "empty";
    fail.textContent = humanError(e).text;
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "btn btn-quiet";
    retry.style.marginTop = "10px";
    retry.textContent = uiText("ui.ui.kit.window.views.files.5189135a61");
    retry.addEventListener("click", () => void render(container, options));
    fail.append(document.createElement("br"), retry);
    container.append(fail);
    return;
  }
  let initial = S.mdSel;
  if (options.skills) {
    const scoped = groups.find(g => g.root.replace(/\/$/, "") === "soul/skills");
    const items = (scoped?.files || groups.flatMap(g => g.files))
      .filter(f => f.path.startsWith(SKILLS_ROOT))
      .map(f => ({ ...f, name: f.path.slice(SKILLS_ROOT.length) }))
      .sort((a, b) => (a.name === "INDEX.md" ? -1 : b.name === "INDEX.md" ? 1 : a.name.localeCompare(b.name)));
    initial = items.find(f => f.path === skillSelections.get(container))?.path || items[0]?.path || "";
    groups = items.length ? [{ group: uiText("ui.ui.kit.window.views.anatomy.29db437a92"), root: SKILLS_ROOT, files: items, total: scoped?.total }] : [];
  } else lastGroups = groups;
  if (!groups.length) {
    container.innerHTML = options.skills ? `<p class="empty">${esc(uiText("window.skills_empty"))}</p>` : uiText("ui.ui.kit.window.views.files.e09774d280");
    return;
  }
  const cols = options.tree ? fileTreeHTML(groups, initial) : groups
    .map((g, i) => {
      const shown = g.files.length;
      const total = typeof g.total === "number" ? g.total : shown;
      // Молчаливый срез был хуже пустоты: из тысячи заметок окно показывало
      // произвольные двести и печатало «200» как их полное число.
      const count = total > shown ? uiText("ui.ui.kit.window.views.files.872e50273d", {p0: String(shown), p1: String(total)}) : String(shown);
      return `<details class="fold" ${i === 0 || (S.mdSel || "").startsWith(g.root) ? "open" : ""}>
      <summary><b>${esc(g.group)}</b> <span class="muted">${esc(count)}</span></summary>
      <div class="fold-body" style="padding:0 6px 8px">${
        total > shown ? uiText("ui.ui.kit.window.views.files.a6b3be9114", {p0: String(shown), p1: String(total)}) : ""
      }${g.files
        .map(
          (f) => `<div class="item" role="button" tabindex="0" aria-current="${f.path === S.mdSel}" data-path="${esc(f.path)}">
          <span>${esc(f.name)}${f.readonly ? uiText("ui.ui.kit.window.views.files.ae43390f9f") : ""}</span><span class="n">${fmtAge(f.mtime)}</span></div>`,
        )
        .join("")}</div>
    </details>`;
    })
    .join("");
  container.innerHTML = uiText("ui.ui.kit.window.views.files.5e200a884a", {p0: String(cols)});
  for (const el of container.querySelectorAll<HTMLElement>(".item[data-path]")) {
    el.addEventListener("keydown", e => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); el.click(); }
    });
    // Раньше здесь стоял голый `void open(...)`: при обрыве трубы api() бросал,
    // ловца не было, и правая половина навсегда оставалась в «читаю…».
    el.addEventListener("click", () => {
      const main = q<HTMLElement>("#md-main", container);
      safeRender(main, () => open(container, el.dataset.path!, false, options.skills));
    });
  }
  if (initial) safeRender(q<HTMLElement>("#md-main", container), () => open(container, initial, false, options.skills));
}

async function open(container: HTMLElement, path: string, side = false, skills = false) {
  if (skills) skillSelections.set(container, path);
  else S.mdSel = path;
  for (const el of container.querySelectorAll<HTMLElement>(".item[data-path]")) {
    el.setAttribute("aria-current", String(el.dataset.path === path));
  }
  const main = q<HTMLElement>("#md-main", container);
  const request = {};
  documentReads.set(main, request);
  main.innerHTML = uiText("ui.ui.kit.window.views.files.fe732bbd85");
  // Чтение файла может отказать тоже — и правая половина не должна застревать
  // в вечном «читаю…» (тот же живой случай: отказ маскировался молчанием).
  let doc: Doc;
  try {
    doc = await api<Doc>("/api/md?path=" + encodeURIComponent(path));
  } catch (e) {
    if (documentReads.get(main) !== request) return;
    main.innerHTML = failHTML(humanError(e).text, { retry: false });
    bindFail(main);
    return;
  }
  if (documentReads.get(main) !== request) return;
  if (doc.error) {
    // Труба отдаёт сырое `FileNotFoundError: [WinError 2] … 'C:\…'`; владельцу
    // нужно слово, а не имя класса исключения. Сырое — в складку.
    const messages: Record<string, string> = {
      not_found: uiText("ui.ui.kit.window.views.files.f2e08b1696"),
      denied: uiText("ui.ui.kit.window.views.files.76cd1de634"),
      io: uiText("ui.ui.kit.window.views.files.a35e26db2d"),
      outside: uiText("ui.ui.kit.window.views.files.5523e9d85d"),
      not_markdown: uiText("ui.ui.kit.window.views.files.f6c5df2ca7"),
      too_big: uiText("ui.ui.kit.window.views.files.20ba8e2529"),
    };
    main.innerHTML = failHTML(doc.error, { retry: false, message: messages[doc.code || ""] });
    bindFail(main);
    return;
  }
  const text = doc.text || "";
  // Отпечаток прочитанного. Труба сверяет его при записи и отвечает 409, если
  // файл сменился, — но только если окно его ПРИСЛАЛО. Пока окно не присылало,
  // защита не срабатывала никогда: правку агента (включая конституцию) окно
  // затирало молча, и единственным рубежом оставалась копия .md.bak.
  const seenMtime = exactStamp(doc.mtime_ns);
  // «Править» на файле, который труба править не даст, — обещание, за которое
  // владелец платит потерянным текстом: отказ приходил только по «Сохранить».
  const readonly = !!doc.readonly || !!doc.tail || container.closest("#app")?.classList.contains("claude-layout") === true;
  const prev = prevVersion(path);
  main.innerHTML = uiText("ui.ui.kit.window.views.files.d3be1a6428", {p0: String(esc(path)), p1: String(readonly ? "" : uiText("ui.ui.kit.window.views.files.fabf8d13bb")), p2: String(doc.readonly ? uiText("ui.ui.kit.window.views.files.b4288abd7b") : ""), p3: String(doc.tail_note ? `<p class="field-hint">${esc(doc.tail_note)}</p>` : ""), p4: String(prev
        ? uiText("ui.ui.kit.window.views.files.d1ffe24f93", {p0: String(esc(fmtAge(prev.mtime)))})
        : ""), p5: String(md(text))});
  if (prev) bindDiff(main, prev.path, text);
  if (!side && !skills) parkAfterRender(path);  // после рендера документа — см. парковку выше
  if (readonly) return;
  const editor = q<HTMLTextAreaElement>(".md-editor", main);
  const viewBox = q<HTMLElement>("#md-view", main);
  const editBox = q<HTMLElement>("#md-editor", main);
  const receipt = q<HTMLElement>("#md-receipt", main);
  const conflictBox = q<HTMLElement>("#md-conflict", main);
  editor.value = text;
  q("#md-edit", main).addEventListener("click", () => {
    viewBox.hidden = true;
    editBox.hidden = false;
    editor.focus();
  });
  q("#md-cancel", main).addEventListener("click", () => {
    editor.value = text;
    conflictBox.hidden = true;
    editBox.hidden = true;
    viewBox.hidden = false;
  });

  /** `stamp` = undefined — писать поверх сознательно, без сверки отпечатка. */
  const write = async (stamp: string | undefined) => {
    receipt.className = "receipt";
    receipt.textContent = uiText("ui.ui.kit.window.views.files.61ccb49c68");
    try {
      await post("/api/md", { path, text: editor.value, mtime_ns: stamp });
      toast(uiText("ui.ui.kit.window.views.files.56aca7466e"));
      await open(container, path);
    } catch (e) {
      if (e instanceof ApiError && e.code === "conflict") {
        // Развилка вместо молчания. Текст владельца остаётся в поле — что бы он
        // ни выбрал, набранное не пропадает.
        receipt.className = "receipt err";
        receipt.textContent = uiText("ui.ui.kit.window.views.files.6bbbc8a595");
        await showConflict();
        return;
      }
      receipt.className = "receipt err";
      receipt.textContent = uiText("ui.ui.kit.window.views.files.55932347ab") + humanError(e).text;
    }
  };

  const showConflict = async () => {
    let theirs = "";
    try {
      const fresh = await api<Doc>("/api/md?path=" + encodeURIComponent(path));
      theirs = fresh.text || "";
    } catch {
      theirs = "";   // не прочиталось — развилку всё равно показываем
    }
    conflictBox.hidden = false;
    conflictBox.innerHTML = uiText("ui.ui.kit.window.views.files.e6af46ae13", {p0: String(theirs ? uiText("ui.ui.kit.window.views.files.828d9eb8cb", {p0: String(esc(theirs))}) : "")});
    q("#md-reread", conflictBox).addEventListener("click", () => {
      safeRender(main, () => open(container, path));
    });
    q("#md-force", conflictBox).addEventListener("click", () => {
      conflictBox.hidden = true;
      void write(undefined);
    });
  };

  q("#md-save", main).addEventListener("click", () => void write(seenMtime));
}

/** «Что изменилось»: прошлая версия читается по нажатию, а не всегда. */
function bindDiff(main: HTMLElement, prevPath: string, current: string) {
  const btn = main.querySelector<HTMLButtonElement>("#md-diff");
  const out = main.querySelector<HTMLElement>("#md-diff-out");
  if (!btn || !out) return;
  btn.addEventListener("click", () => {
    btn.disabled = true;
    btn.textContent = uiText("ui.ui.kit.window.views.files.b7eefd36b7");
    safeRender(out, async () => {
      const doc = await api<Doc>("/api/md?path=" + encodeURIComponent(prevPath));
      btn.disabled = false;
      btn.textContent = uiText("ui.ui.kit.window.views.files.bc016a1cbc");
      if (doc.error) {
        out.innerHTML = failHTML(doc.error, { retry: false });
        bindFail(out);
        return;
      }
      const before = doc.text || "";
      const meta = versionMeta(before);
      const why = meta.reason
        ? uiText("ui.ui.kit.window.views.files.0e7d9d9698", {p0: String(meta.by ? " (" + esc(meta.by) + ")" : ""), p1: String(esc(meta.reason))})
        : "";
      out.innerHTML = `<p class="field-hint mono">${esc(prevPath)}${meta.version ? uiText("ui.ui.kit.window.views.files.aaca4567c9") + esc(meta.version) : ""}</p>${why}${diffHTML(before, current)}`;
    });
  });
}
