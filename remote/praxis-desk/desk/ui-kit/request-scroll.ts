/** One reading surface. Navigation targets are positions, never separate pages. */
import { parseRequest, json, type RequestData, type Group } from "./request-parse";
import { button, node, paper, highlight, chunks } from "./request-paper";

export type Place={path:string;sub:number;ratio:number};
export type Prefs={size:number;literal:boolean};
const names={system:"Системный текст",messages:"Сообщения",tools:"Инструменты"};
const n=(v:number)=>v.toLocaleString("ru-RU");
function action(text:string,title:string,fn:()=>void,cls=""){
  const b=button(text,fn,cls);b.title=title;b.setAttribute("aria-label",title);return b;
}

export function documentView(box:HTMLElement,data:RequestData,prefs:Prefs,start?:Place){
  const leaves=parseRequest(data);
  const root=node("div","rq-document"),line=node("div","rq-controls");
  const grid=node("div","rq-grid"),rail=node("nav","rq-toc"),toc=node("div","rq-titles");
  const frame=node("div","rq-scroll"),article=node("article","rq-paper");
  const progress=node("div","rq-progress"),fill=node("i");
  const history:Place[]=[];
  const blocks:HTMLElement[]=[],links:HTMLButtonElement[]=[];
  const byPath=new Map<string,number>();
  const heads=new Map<Group,number>();
  let lastMessage=-1;
  let active=-1,scrollTask=0,searchTask=0,match=0;
  let hits:HTMLElement[]=[];
  let query="";
  const long=leaves.length>80||data.bytes>240000;
  article.classList.toggle("rq-long",long);
  function prepare(i:number){
    if(!long)return;
    for(let j=Math.max(0,i-2);j<=Math.min(i+2,blocks.length-1);j++)
      blocks[j].classList.add("rq-open");
  }
  const panel=node("div","rq-inspector"),raw=node("pre","rq-source");
  const tools=node("div","rq-preferences"),settings=node("div","rq-prefbuttons");
  const search=node("div","rq-search"),find=node("input","rq-find");
  const results=node("span","rq-hits");
  const jump=action("Оглавление","Оглавление запроса",()=>toggle(rail),"rq-outline");
  const back=action("↩","Вернуться к месту чтения",()=>{
    const last=history.pop();if(last)restore(last);
    back.hidden=!history.length;
  },"rq-back");
  back.hidden=true;
  const openFind=action("Поиск","Найти в тексте",()=>{toggle(search);if(!search.hidden)find.focus()},"rq-find-button");
  const configure=action("Аа","Вид и сведения о записи",()=>toggle(tools),"rq-options");
  const exit=()=>{rail.classList.remove("opened");jump.setAttribute("aria-expanded","false")};
  const closeInspector=()=>{panel.hidden=true;raw.textContent=""};
  const footer=node("span","rq-reading");
  const compact=()=>matchMedia("(max-width: 860px)").matches;
  function toggle(target:HTMLElement){
    const open=target===rail?!rail.classList.contains("opened"):target.hidden;
    exit();closeInspector();
    tools.hidden=true;search.hidden=true;
    if(target!==search||!open)clearSearch();
    for(const [trigger,item] of [[openFind,search],[configure,tools],[jump,rail]] as const)
      trigger.setAttribute("aria-expanded",String(open&&item===target));
    if(!open)return;
    if(target===rail){rail.classList.add("opened");reveal()}
    else target.hidden=false;
  }
  function closeMenus(){
    if(rail.classList.contains("opened")){exit();return true}
    if(!panel.hidden){closeInspector();return true}
    if(!tools.hidden){toggle(tools);return true}
    if(!search.hidden){toggle(search);clearSearch();return true}
    return false;
  }
  const top=(i:number)=>blocks[i].offsetTop;
  function locate(){
    let a=0,b=blocks.length;
    const y=frame.scrollTop+28;
    while(a+1<b){const m=(a+b)>>1;if(top(m)<=y)a=m;else b=m}
    return a;
  }
  function place():Place|undefined{
    if(!blocks.length)return;
    const i=locate(),path=leaves[i].path;
    return {path,sub:i-byPath.get(path)!,ratio:Math.max(0,(frame.scrollTop+16-top(i))/Math.max(1,blocks[i].offsetHeight))};
  }
  function restore(pos:Place){
    const first=byPath.get(pos.path);
    if(first===undefined)return;
    const i=leaves[first+pos.sub]?.path===pos.path?first+pos.sub:first;
    prepare(i);
    frame.scrollTop=Math.max(0,top(i)+pos.ratio*blocks[i].offsetHeight-16);
    update();
  }
  function remember(){
    const pos=place();
    if(pos){history.push(pos);if(history.length>32)history.shift();back.hidden=false}
  }
  function go(i:number){
    if(!blocks[i])return;
    remember();exit();closeInspector();prepare(i);
    frame.scrollTop=Math.max(0,top(i)-12);update();
  }
  function reveal(){
    const b=links[active];if(!b||!toc.clientHeight)return;
    const at=b.offsetTop;
    if(at<toc.scrollTop||at+b.clientHeight>toc.scrollTop+toc.clientHeight)
      toc.scrollTop=Math.max(0,at-toc.clientHeight*.28);
  }
  function update(){
    scrollTask=0;
    if(!blocks.length||!frame.clientHeight)return;
    const pct=Math.min(100,Math.max(0,Math.round(100*frame.scrollTop/Math.max(1,frame.scrollHeight-frame.clientHeight))));
    fill.style.width=pct+"%";
    const i=locate();
    if(i!==active){
      links[active]?.removeAttribute("aria-current");
      active=i;links[i].setAttribute("aria-current","location");reveal();
    }
    footer.textContent=(compact()?"":names[leaves[i].group]+"  ·  ")+pct+"%";
  }
  function draw(){
    const body=document.createDocumentFragment(),columns=compact()?36:73;
    blocks.length=0;
    leaves.forEach((item,i)=>{
      const block=node("section","rq-block");
      block.dataset.group=item.group;
      if(i>0&&item.path===leaves[i-1].path)block.dataset.continued="";
      if(item.accent)block.dataset.kind=item.accent;
      paper(block,item,go,prefs.literal?"literal":"read");
      if(i===heads.get(item.group)){
        block.prepend(node("div","rq-division",names[item.group]));
      }
      if(long){
        const chars=block.textContent?.length||0;
        const h=88+Math.ceil(chars/columns)*28;
        block.style.setProperty("--rq-estimate",h+"px");
      }
      blocks.push(block);body.append(block);
    });
    article.replaceChildren(body);
    if(!blocks.length)article.append(node("p","rq-empty","В этой записи нет текста."));
  }
  const contents=document.createDocumentFragment();
  leaves.forEach((item,i)=>{
    if(!byPath.has(item.path))byPath.set(item.path,i);
    if(item.group==="messages")lastMessage=i;
    if(!heads.has(item.group)){
      heads.set(item.group,i);
      const heading=button(names[item.group],()=>go(i),"rq-index-label");
      contents.append(heading);
    }
    const b=button("",()=>go(i),"rq-leaf"),label=item.group==="messages"?item.label:"";
    if(item.level&&item.level>2)b.classList.add("rq-sub");
    if(item.accent)b.dataset.kind=item.accent;
    if(label)b.append(node("small","",label));
    b.append(node("span","",item.title||item.label));b.title=item.path;
    links.push(b);contents.append(b);
  });
  const quick=node("div","rq-jumps");
  for(const [g,i] of heads){
    const dest=g==="messages"?lastMessage:i;
    quick.append(button(g==="messages"?"Конец переписки":g==="system"?"Начало":"Инструменты",()=>go(dest)));
  }
  const navHead=node("div","rq-navhead");
  navHead.append(node("strong","","Оглавление"),action("×","Скрыть оглавление",exit));
  toc.append(contents);rail.append(navHead,quick,toc);rail.setAttribute("aria-label","Оглавление запроса");

  function removeMarks(){
    const parents=new Set<Node>();
    for(const mark of hits){if(mark.parentNode)parents.add(mark.parentNode);mark.replaceWith(mark.textContent||"")}
    parents.forEach(p=>p.normalize());
    hits=[];results.textContent="";
  }
  function clearSearch(){
    clearTimeout(searchTask);find.value="";query="";removeMarks();
  }
  function showHit(delta:number){
    if(!hits.length)return;
    hits[match]?.classList.remove("current");
    match=(match+delta+hits.length)%hits.length;
    const mark=hits[match];mark.classList.add("current");
    const owner=mark.closest<HTMLElement>(".rq-block");if(owner)prepare(blocks.indexOf(owner));
    for(let p=mark.parentElement;p&&p!==article;p=p.parentElement)
      if(p instanceof HTMLDetailsElement)p.open=true;
    results.textContent=(match+1)+" / "+hits.length+(hits.length===2000?"+":"");
    frame.scrollTop+=mark.getBoundingClientRect().top-frame.getBoundingClientRect().top-frame.clientHeight*.26;
    update();
  }
  function searchNow(){
    clearTimeout(searchTask);
    const value=find.value.trim().toLocaleLowerCase("ru");
    if(value===query)return;
    removeMarks();query=value;
    if(!query)return;
    highlight(article,query);
    hits=Array.from(article.querySelectorAll("mark"));match=0;
    if(!hits.length){results.textContent="Нет совпадений";return}
    const first=hits[0].closest(".rq-block");
    if(first!==blocks[locate()])remember();
    showHit(0);
  }
  find.type="search";find.placeholder="Найти в тексте";find.autocomplete="off";find.spellcheck=false;
  find.maxLength=240;find.setAttribute("aria-label",find.placeholder);
  find.oninput=()=>{clearTimeout(searchTask);searchTask=window.setTimeout(searchNow,160)};
  find.onkeydown=e=>{if(e.key==="Enter"){e.preventDefault();if(query===find.value.trim().toLocaleLowerCase("ru"))showHit(e.shiftKey?-1:1);else searchNow()}};
  results.setAttribute("aria-live","polite");
  search.append(find,results,action("↑","Предыдущее совпадение",()=>showHit(-1)),action("↓","Следующее совпадение",()=>showHit(1)),
    action("×","Закрыть поиск",()=>{toggle(search);clearSearch()}));
  const font=node("span","rq-font");
  function resize(by:number){
    const pos=place();
    prefs.size=Math.max(14,Math.min(26,prefs.size+by));font.textContent=prefs.size+" px";
    root.style.setProperty("--rq-size",prefs.size+"px");if(pos)restore(pos);
  }
  const plain=action("Дословно","Читать текст без оформления",()=>{
    const pos=place();prefs.literal=!prefs.literal;
    plain.setAttribute("aria-pressed",String(prefs.literal));draw();if(pos)restore(pos);
  },"rq-mode");
  plain.setAttribute("aria-pressed",String(prefs.literal));
  const inspect=()=>{toggle(tools);const i=locate();if(!blocks[i])return;
    chunks(raw,leaves[i].path+"\n\n"+json(leaves[i].data),false);
    panel.hidden=false;raw.scrollTop=0;
  };
  const copy=action("Скопировать блок","Скопировать текст текущего блока",async()=>{
    const i=locate();if(!blocks[i])return;
    const path=leaves[i].path;
    const text=leaves[i].group==="tools"?json(leaves[i].data):leaves.filter(l=>l.path===path).map(l=>l.original??l.text??json(l.data)).join("");
    try{await navigator.clipboard.writeText(text);copy.textContent="Скопировано"}
    catch{copy.textContent="Нет доступа к буферу"}
    window.setTimeout(()=>copy.textContent="Скопировать блок",1500);
  });
  settings.append(action("А−","Уменьшить шрифт",()=>resize(-2)),font,action("А+","Увеличить шрифт",()=>resize(2)),plain,
    button("JSON блока",inspect,"rq-json"),copy);
  const about=node("details","rq-info");
  about.append(node("summary","","О записи"),node("p","",(data.fallback?"Использована замена перед отправкой. ":"")+
    "Сохранённый вход до преобразований провайдера. Сверена контрольная сумма исходного файла. Защищённые части отфильтрованы."),
    node("p","",n(data.bytes)+" Б · "+n(data.messages.length)+" сообщ. · "+n(data.tools.length)+" инстр."+
      (data.hidden?" · Скрыто при чтении "+n(data.hidden):"")+(data.omitted?" · Есть пропуски в исходнике":"")),
    node("code","",data.run+"\n"+data.call_id+"\nSHA-256 "+data.sha256));
  tools.append(settings,about);
  const ph=node("div","rq-navhead");
  ph.append(node("strong","","JSON блока после фильтрации"),button("К тексту",closeInspector));panel.append(ph,raw);
  tools.hidden=panel.hidden=search.hidden=true;
  const spacer=node("span","rq-spacer");
  const end=action("К концу","К последнему сообщению перед ответом",()=>{
    const i=lastMessage;if(i>=0)go(i);
  },"rq-end");
  end.hidden=!heads.has("messages");
  line.append(back,jump,end,spacer,footer,openFind,configure);
  progress.append(fill);frame.append(article);frame.tabIndex=0;frame.setAttribute("aria-label","Текст запроса");
  grid.append(rail,frame,panel);root.append(line,search,tools,progress,grid);
  box.replaceChildren(root);
  resize(0);draw();if(start)restore(start);else update();
  frame.onscroll=()=>{if(!scrollTask)scrollTask=requestAnimationFrame(update)};
  const observer=new ResizeObserver(()=>{if(!scrollTask)scrollTask=requestAnimationFrame(update)});
  observer.observe(frame);
  return {place,closeMenus,search:()=>{
    if(search.hidden)toggle(search);
    find.focus();find.select();
  },destroy:()=>{observer.disconnect();clearTimeout(searchTask);cancelAnimationFrame(scrollTask);frame.onscroll=null}};
}
