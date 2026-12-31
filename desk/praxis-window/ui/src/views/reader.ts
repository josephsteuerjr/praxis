import { api, ApiError, bytes, el, md, post, toast, why } from "../core";
import { btn, caption as t, glyph, places, recall, store } from "../library";

interface Doc {
  path: string; size: number; mtime_ns: string; readonly: boolean;
  text?: string; image?: string; mime?: string; next?: number; error?: string;
}
const parent = (path:string) => path.split("/").slice(0,-1).join("/");
const leaf = (path:string) => path.split("/").pop()!;
const notes = (path:string) => path==="memory/notes/events.jsonl";
function events(text:string) {
  const list=document.createDocumentFragment();
  for (const line of text.split("\n")) {
    if (!line.trim()) continue;
    const item=el("section","note-event");
    try {
      const row=JSON.parse(line);
      if (!row || typeof row.text!=="string") throw new Error();
      const when=new Date(typeof row.ts==="number"?row.ts*1000:row.ts);
      const day=isNaN(when.valueOf())?row.ts:when.toLocaleString("ru-RU",{day:"numeric",month:"long",year:"numeric",hour:"2-digit",minute:"2-digit"});
      item.append(el("header","",[day,row.event_type,row.kind].filter(Boolean).join("  ·  ")));
      const body=el("div");
      body.textContent=row.text;
      item.append(body);
    } catch {item.textContent=line;}
    list.append(item);
  }
  return list;
}
const markdown = (path:string) => /\.(md|markdown|mdx)$/i.test(path);
const unique = (a:string[], path:string) => [path, ...a.filter(p=>p!==path)];

export function reader(pane:HTMLElement, toggle:HTMLButtonElement, navigate:(dir:string)=>void,
                       changed:(path:string, opened:boolean)=>void) {
  const app = document.getElementById("app")!;
  const main = el("section","reading");
  const toolbar = el("div","read-toolbar");
  const name = el("div","read-name");
  const actions = el("div","read-actions");
  const body = el("div","read-scroll");
  body.tabIndex = 0;
  const article = el("article","page-text");
  const footer = el("footer","read-footer");
  const info = el("span","read-info");
  const percent = el("span","read-percent");
  const progress = el("div","read-progress");
  const track = el("div","read-track");
  track.append(progress);
  const findBox = el("div","read-find");
  findBox.hidden = true;
  const field = el("input");
  field.placeholder = t("find");
  field.setAttribute("aria-label",t("find"));
  const hits = el("span");
  findBox.append(field,hits,btn(t("prevhit"),"prev",()=>jump(-1)),btn(t("nexthit"),"next",()=>jump(1)),btn(t("close"),"close",closeFind));
  const popup = el("div","book-menu");
  popup.hidden = true;
  const status = el("div","read-status");
  status.setAttribute("role","status");
  toolbar.append(toggle,name,actions);
  footer.append(info,percent,track);
  main.append(toolbar,popup,findBox,body,status,footer);
  pane.append(main);
  let current = "", doc: Doc | undefined;
  let draft: HTMLTextAreaElement | null = null, saving = false;
  let source = false, focus = false, imageZoom = false;
  let controller:AbortController | undefined;
  let size = recall("typeSize",20);
  let sans = recall("sans",false), wide = recall("wide",false);
  let stars = recall<string[]>("stars",[]), recent = recall<string[]>("recent",[]);
  const positions = new Map<string,number>(recall("positions",[]));
  let marks:HTMLElement[] = [], matchIndex = 0, pending = 0;
  let menuButton:HTMLButtonElement | null = null;
  const star = btn(t("star"),"favorites",()=>{
    stars = stars.includes(current) ? stars.filter(p=>p!==current) : unique(stars,current);
    store("stars",stars); controls(); changed(current,false);
  });
  const outline = btn(t("outline"),"outline",()=>{
    if (!showMenu(outline)) return;
    for (const h of article.querySelectorAll<HTMLElement>("h1,h2,h3,h4,h5,h6")) {
      const item = btn(h.textContent||"",undefined,()=>{closeMenu();h.scrollIntoView({block:"start"});});
      item.dataset.level = h.tagName;
      popup.append(item);
    }
  });
  const find = btn(t("find")+" · Ctrl+F","find",openFind);
  const style = btn(t("style"),undefined,()=>{
    if (!showMenu(style)) return;
    const value = el("b","",String(size));
    const less = btn(t("smaller"),undefined,()=>apply(size-1));
    const more = btn(t("larger"),undefined,()=>apply(size+1));
    less.textContent = "A−"; more.textContent = "A+";
    const row = el("div","type-size");
    row.append(less,value,more);
    const fonts = el("div","type-face");
    const book = btn(t("book"),undefined,()=>{sans=false;apply(size);});
    const plain = btn(t("sans"),undefined,()=>{sans=true;apply(size);});
    const width = btn(t("wide"),undefined,()=>{wide=!wide;apply(size);});
    fonts.append(book,plain);
    popup.append(el("strong","",t("style")),row,fonts,width);
    if (markdown(current) || notes(current)) popup.append(btn(t(source?"formatted":"source"),"source",()=>{
      source=!source;closeMenu();closeFind();render(ratio());
    },true));
    function apply(px:number) {
      const before=ratio();
      size = Math.min(34,Math.max(14,px));
      less.disabled = size<=14; more.disabled = size>=34;
      value.textContent=String(size);
      book.setAttribute("aria-pressed",String(!sans));
      plain.setAttribute("aria-pressed",String(sans));
      width.setAttribute("aria-pressed",String(wide));
      store("typeSize",size); store("sans",sans); store("wide",wide);
      typography(); restore(before);
    }
    apply(size);
  });
  style.textContent = "Aa";
  const focusBtn = btn(t("focus"),"focus",()=>setFocus(!focus));
  focusBtn.title+=" · F11";
  const edit = btn(t("edit"),"notes",()=>{ if (doc && !doc.readonly) beginEdit(); });
  const save = btn(t("save"),undefined,()=>void persist());
  save.classList.add("primary");
  const cancel = btn(t("cancel"),undefined,()=>{ if (discard()) render(positions.get(current)); });
  const copy = btn(t("copy"),"copy",async()=>{
    try { await navigator.clipboard.writeText(current);toast(t("copied")); } catch { window.prompt(t("copy"),current); }
  });
  const dismiss = btn(t("close"), "close", () => {
    if (!discard()) return;
    controller?.abort();
    closeMenu();closeFind();remember();setFocus(false);
    current="";doc=undefined;store("file","");
    article.replaceChildren();home();body.scrollTop=0;
    changed("",false);
  });
  dismiss.classList.add("close-document");
  const locate = btn(t("location"),"all",()=>navigate(parent(current)));
  function typography() {
    main.style.setProperty("--read-size",size+"px");
    main.classList.toggle("plain",sans);
    main.classList.toggle("wide",wide);
  }
  typography();
  function showMenu(anchor:HTMLButtonElement) {
    const closing = menuButton === anchor;
    closeMenu();
    if (closing) return false;
    popup.hidden=false; menuButton=anchor;
    popup.classList.toggle("toc",anchor===outline);
    anchor.setAttribute("aria-expanded","true");
    popup.style.right = Math.max(10,main.getBoundingClientRect().right-anchor.getBoundingClientRect().right)+"px";
    return true;
  }
  function closeMenu() {
    menuButton?.setAttribute("aria-expanded","false");
    menuButton=null;popup.hidden=true;popup.replaceChildren();
  }
  document.addEventListener("pointerdown", e=>{
    if (e.target instanceof Node && !popup.contains(e.target) && !menuButton?.contains(e.target)) closeMenu();
  });
  function setFocus(on:boolean) {
    if (on===focus) return;
    const before=ratio();
    focus=on; app.classList.toggle("book-focus",on);
    focusBtn.title=t(on?"exit":"focus")+" · F11";
    focusBtn.setAttribute("aria-label",t(on?"exit":"focus"));
    focusBtn.innerHTML=glyph(on?"exit":"focus");
    if (on) focusBtn.append(el("span","","Esc"));
    closeMenu();restore(before);
  }
  function ratio() { return Math.min(1,body.scrollTop/Math.max(1,body.scrollHeight-body.clientHeight)); }
  function restore(value=0) { body.scrollTop=value*(body.scrollHeight-body.clientHeight); updateProgress(); }
  function updateProgress() {
    const v=body.scrollHeight<=body.clientHeight+1 ? 100 : Math.round(100*ratio());
    progress.style.width=v+"%";
    percent.textContent=v+"%";
  }
  function remember() {
    if (!doc || draft || !body.clientHeight || doc.image || doc.next || !article.isConnected) return;
    positions.delete(current); positions.set(current,ratio());
    if (positions.size>100) positions.delete(positions.keys().next().value!);
    store("positions",Array.from(positions));
  }
  body.onscroll=()=>{updateProgress();clearTimeout(pending);pending=window.setTimeout(remember,200);};
  window.addEventListener("pagehide",remember);
  new ResizeObserver(updateProgress).observe(body);
  function controls() {
    const starred=stars.includes(current);
    star.title=t(starred?"unstar":"star");star.setAttribute("aria-label",star.title);
    star.setAttribute("aria-pressed",String(starred));
    name.replaceChildren();
    name.title=current;
    if (current) {
      const path=el("span","",parent(current));
      name.append(el("b","",leaf(current)),path);
    } else name.textContent=t("library");
    actions.replaceChildren();
    footer.hidden=!doc;
    if (draft) { actions.append(cancel,save); return; }
    if (!doc) { if (current) actions.append(dismiss); return; }
    actions.append(star);
    if (!doc.image) {
      if (article.querySelector("h1,h2,h3,h4,h5,h6")) actions.append(outline);
      actions.append(find,style);
      if (!doc.readonly) actions.append(edit);
    }
    actions.append(focusBtn,dismiss);
    const date = new Date(Number(doc.mtime_ns)/1e6).toLocaleString("ru-RU",{day:"numeric",month:"short",year:"numeric",hour:"2-digit",minute:"2-digit"});
    info.textContent=[bytes(doc.size),date,doc.readonly?t("readonly"):""].filter(Boolean).join("  ·  ");
    footer.prepend(locate,copy);
    updateProgress();
  }
  let findTimer=0;
  function clearMarks() {
    clearTimeout(findTimer);
    const parents=new Set<Node>();
    for (const m of marks) {
      if (m.parentNode) parents.add(m.parentNode);
      m.replaceWith(document.createTextNode(m.textContent||""));
    }
    parents.forEach(n=>n.normalize());
    marks=[];matchIndex=-1;hits.textContent="";
  }
  function closeFind() {
    clearMarks();findBox.hidden=true;field.value="";
  }
  function openFind() {
    if (!doc || doc.image || draft) return;
    closeMenu();findBox.hidden=false;field.focus();field.select();
  }
  function jump(step:number) {
    if (!marks.length) return;
    marks[matchIndex]?.classList.remove("match");
    matchIndex=(matchIndex+step+marks.length)%marks.length;
    const mark=marks[matchIndex];
    mark.classList.add("match");
    mark.scrollIntoView({block:"center"});
    hits.textContent=(matchIndex+1)+" / "+marks.length+(marks.length===3000?"+":"");
  }
  function highlight() {
    clearMarks();
    if (!field.value) return;
    const pattern = new RegExp(field.value.replace(/[.*+?^$()|[\]\\]/g,"\\$&"),"giu");
    const walker=document.createTreeWalker(article,NodeFilter.SHOW_TEXT);
    const nodes:Text[]=[];
    while (walker.nextNode()) nodes.push(walker.currentNode as Text);
    for (const text of nodes) {
      const parts=document.createDocumentFragment();
      let pos=0;
      for (const hit of text.data.matchAll(pattern)) {
        const mark=el("mark","",hit[0]);
        parts.append(text.data.slice(pos,hit.index),mark);marks.push(mark);
        pos=hit.index!+hit[0].length;
        if (marks.length>=3000) break;
      }
      if (pos) {parts.append(text.data.slice(pos));text.replaceWith(parts);}
      if (marks.length>=3000) break;
    }
    hits.textContent="0 / 0";jump(1);
  };
  field.oninput=()=>{ clearTimeout(findTimer); findTimer=window.setTimeout(highlight,95); };
  field.onkeydown=e=>{if (e.key==="Enter") {e.preventDefault();jump(e.shiftKey?-1:1);}};
  function discard() {
    if (saving || (draft && draft.value!==doc?.text && !confirm(t("discard")))) return false;
    status.textContent="";draft=null;return true;
  }
  function beginEdit() {
    if (!doc || doc.readonly) return;
    setFocus(false);remember();closeFind();closeMenu();
    draft=el("textarea","book-edit");
    draft.setAttribute("aria-label",t("edit")+" "+current);
    draft.spellcheck=false;draft.value=doc.text??"";
    body.replaceChildren(draft);controls();draft.focus();
    draft.scrollTop=(positions.get(current)??0)*(draft.scrollHeight-draft.clientHeight);
  }
  async function persist() {
    if (!doc || !draft || saving) return;
    saving=true;save.disabled=cancel.disabled=draft.readOnly=true;
    try {
      const text=draft.value;
      const result=await post<Doc>("/api/md",{path:current,text,mtime_ns:doc.mtime_ns});
      if (result.error || !result.mtime_ns) throw new Error(result.error||t("unavailable"));
      doc={...doc,...result,text}; draft=null;status.textContent="";render(positions.get(current));
      toast(t("saved"));changed(current,false);
    } catch (error) {
      status.textContent=error instanceof ApiError && error.status===409 ? t("conflict") : why(error);
    } finally {
      save.disabled=cancel.disabled=saving=false;
      if(draft) draft.readOnly=false;
    }
  }
  window.addEventListener("beforeunload",e=>{
    if (saving || draft && draft.value!==doc?.text) {e.preventDefault();e.returnValue=true;}
  });
  function notice(message:string,retry=false) {
    const box=el("div","read-notice");
    box.append(el("p","",message));
    if (retry) box.append(btn(t("again"),"refresh",()=>void open(current),true));
    body.replaceChildren(box);controls();
  }
  function render(value=0) {
    if (!doc) return;
    article.replaceChildren();
    body.replaceChildren(article);
    const formatted=(markdown(current)||notes(current))&&!source;
    article.classList.toggle("raw",!formatted);
    if (doc.image) {
      const img=el("img","book-image");
      img.src="data:"+doc.mime+";base64,"+doc.image;
      img.alt=leaf(current);img.onload=updateProgress;
      img.onclick=()=>{imageZoom=!imageZoom;img.classList.toggle("full",imageZoom);updateProgress();};
      article.append(img);
    } else if (formatted && notes(current)) {
      article.append(events(doc.text??""));
    } else if (formatted) {
      article.innerHTML=md(doc.text??"");
    } else article.textContent=doc.text??"";
    if (!article.textContent && !doc.image) article.append(el("p","muted","∅"));
    if (doc.next) {
      const more=btn(t("more")+" · "+bytes(doc.next)+" / "+bytes(doc.size),undefined,()=>void open(current,false,true));
      more.classList.add("read-next");body.append(more);
    }
    controls();restore(value);
  }
  async function open(path:string, noPreview=false, append=false) {
    if (!discard()) return;
    closeMenu();closeFind();
    const top=body.scrollTop;
    if (!append) {
      remember();source=false;imageZoom=false;current=path;doc=undefined;
      notice(t(noPreview?"nopreview":"load"));
      changed(current,true);
    }
    controller?.abort();
    if (noPreview) return;
    const mine=controller=new AbortController();
    const params=new URLSearchParams({path});
    if (append && doc?.next) {
      params.set("offset",String(doc.next));params.set("mtime_ns",doc.mtime_ns);
      const more=body.querySelector<HTMLButtonElement>(".read-next");
      if (more) more.disabled=true;
    }
    try {
      const file=await api<Doc>("/api/window/file?"+params,mine.signal);
      if (mine.signal.aborted) return;
      if (file.error) {
        doc=undefined;notice(t(file.error==="changed"?"changed":file.error==="large"?"large":"nopreview"),file.error==="changed");return;
      }
      if (append) file.text=(doc?.text??"")+(file.text??"");
      doc=file;
      recent=unique(recent,path).slice(0,30);
      store("recent",recent);store("file",path);
      render(positions.get(path));
      if (append) body.scrollTop=top;
      changed(current,false);
    } catch {
      if (mine.signal.aborted) return;
      if (append) {
        const more=body.querySelector<HTMLButtonElement>(".read-next");
        if (more) {more.disabled=false;more.textContent=t("again");}
      } else notice(t("unavailable"),true);
    }
  }
  document.addEventListener("keydown",e=>{
    if (pane.closest("[hidden]")) return;
    if (e.key==="Escape") {
      if (!popup.hidden) closeMenu();
      else if (!findBox.hidden) closeFind();
      else if (focus) setFocus(false);
    }
    if (e.ctrlKey && e.code==="KeyF" && doc && !draft && !doc.image) {e.preventDefault();openFind();}
    if (e.ctrlKey && e.code==="KeyS" && draft) {e.preventDefault();void persist();}
    if (e.key==="F11" && doc && !draft) {e.preventDefault();setFocus(!focus);}
  });
  function home() {
    controls();
    const box=el("div","library-start");
    const cover=el("div","library-cover");
    cover.innerHTML='<svg viewBox="0 0 148 104" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><circle cx="99" cy="44" r="39" fill="var(--accent-soft)" stroke="none"/><path d="M5 93h138M13 93V27h15v66M16 33h9m-9 52h9M28 93V13h17v80M33 21h7m-7 5h7m-7 57h7M46 93V38h14v55M51 44h4m-4 5h4M61 28l14-5 23 65-14 5zM66 34l10-4m6 55 10-4M111 55h20l-3 38h-14zM121 55c-2-20-10-32-18-39M121 54c-1-21 15-25 16-33M119 45C96 44 97 29 97 29q16 0 22 16Zm4 0q7-12 19-8-3 10-19 8Z"/></svg>';
    const heading=el("div");
    heading.append(el("h2","",t("library")),el("p","",t("first")));
    cover.prepend(heading);box.append(cover,el("h3","",t("quick")));
    const grid=el("div","place-grid");
    for (const key of ["people","notes","journal","workspace","soul","favorites"] as const) {
      const item=btn(t(key),key,()=>navigate(places[key]),true);
      item.insertAdjacentHTML("beforeend",glyph("forward"));grid.append(item);
    }
    box.append(grid);body.replaceChildren(box);
  }
  return {
    started:false,
    start() {
      this.started=true;
      const last=recall("file","");
      if (last) void open(last);
      else home();
    },
    open, path:()=>current, paths:(favorites:boolean)=>favorites?stars:recent,
    exitFocus:()=>{closeMenu();setFocus(false);},
  };
}
