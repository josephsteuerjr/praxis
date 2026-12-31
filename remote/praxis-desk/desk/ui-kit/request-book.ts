import { type RequestData } from "./request-parse";
import { node,button } from "./request-paper";
import { documentView,type Place } from "./request-scroll";
import "./request-book.css";

type Read=<T>(path:string,signal:AbortSignal)=>Promise<T>;
type Run={id:string;kind:string;room?:string;title?:string};
type Step={call:string;at:string;bytes?:number;status:string;fallback:boolean;seq?:number;step?:number|null;
  model?:string;uses?:number;messages?:number;output?:number;reason?:string};
type Live={state:string;run?:string;call?:string;fallback?:boolean};
type Pick={run:string;call:string};
type Page={runs:Run[];before?:string};
type Index={run:string;calls:Step[];steps?:Step[];partial?:boolean};
const index="/api/run/requests/index";
const num=(n:number)=>n.toLocaleString("ru-RU");
const time=(at:string|Date)=>new Date(at).toLocaleTimeString("ru-RU",{hour:"2-digit",minute:"2-digit",second:"2-digit"});
const stamp=(id:string)=>{
  const m=id.match(/^run-(\d{4})(\d\d)(\d\d)T(\d\d)(\d\d)(\d\d)/);
  if(!m)return id;
  const d=new Date(m[1]+"-"+m[2]+"-"+m[3]+"T"+m[4]+":"+m[5]+":"+m[6]+"Z");
  return d.toLocaleDateString("ru-RU",{day:"numeric",month:"short"})+" · "+time(d);
};
const kinds:Record<string,string>={chat_turn:"Диалог",task_window:"Задача",heartbeat:"Пробуждение",wake:"Пробуждение",background:"Фоновый ход",scheduler:"По расписанию"};
const kind=(r:Run)=>Object.hasOwn(kinds,r.kind)?kinds[r.kind]:"Ход";
const title=(r:Run)=>r.title||r.room||kind(r)+" · "+r.id.slice(-8);
const action=(s:string,t:string,fn:()=>void,cls:string)=>{
  const b=button(s,fn,cls);b.title=t;b.setAttribute("aria-label",t);return b;
};
const label=(s:Step)=>s.step==null?"Событие №"+s.seq:"Шаг "+s.step;
const outcome=(s:Step)=>{
  if(s.reason==="missing")return "Вход не записан";
  if(s.reason==="large")return "Больше лимита чтения";
  if(s.status==="failed")return "Ошибка вызова";
  if(s.status==="prepared")return "Вход подготовлен";
  if(s.status==="started")return "Вызов начат";
  if(s.uses)return s.uses===1?"Вызов инструмента":"Вызовов инструментов · "+num(s.uses);
  return s.output?"Ответ модели":"Вызов завершён";
};
const compact=()=>matchMedia("(max-width: 690px)").matches;
const denied=(e:unknown)=>e instanceof Error&&(e.message==="нет доступа"||("status" in e&&(e.status===403||e.status===401)));

export function openRequestBook(read:Read,pick?:Pick){
  if(document.querySelector("dialog.rq"))return;
  const dialog=node("dialog","rq");
  dialog.setAttribute("aria-label","Запрос к модели");
  const head=node("header","rq-head"),top=node("div","rq-top"),row=node("div","rq-selects");
  const status=node("span","rq-status"),name=node("strong","rq-title","Запрос к модели");
  const close=action("×","Закрыть читалку",()=>dialog.close(),"rq-close");
  const home=button("‹ Ходы",()=>browse(false),"rq-home");
  const ret=button("К тексту",()=>resume(),"rq-resume");
  const focus=action("⛶","Убрать панели",()=>{
    const on=dialog.classList.toggle("rq-focus");
    const shown=shownSteps.find(s=>s.call===target?.call);
    if(target)name.textContent=on&&shown?label(shown)+" · "+time(shown.at):stamp(target.run);
    focus.textContent=on?"↙":"⛶";focus.setAttribute("aria-pressed",String(on));
    focus.title=on?"Показать панели":"Убрать панели";focus.setAttribute("aria-label",focus.title);
  },"rq-focus-button");
  const take=button("К текущему",()=>{if(latest.run&&latest.call)void open(latest.run,latest.call)},"rq-take");
  take.hidden=ret.hidden=home.hidden=focus.hidden=true;close.autofocus=true;
  top.append(home,name,status,take,ret,focus,close);
  const prev=action("←","Предыдущий шаг",()=>side(-1),"rq-prev");
  const next=action("→","Следующий шаг",()=>side(1),"rq-next");
  const which=action("","Выбрать шаг хода",()=>browse(true),"rq-which");
  const reload=action("↻","Перечитать запись",()=>{if(target)void open(target.run,target.call)},"rq-reload");
  row.append(prev,which,next,reload);row.hidden=true;
  head.append(top,row);
  const catalog=node("section","rq-catalog"),runs=node("section","rq-runs"),steps=node("section","rq-steps");
  const sidebar=node("div","rq-run-head"),runList=node("div","rq-run-list"),stepList=node("div","rq-step-list");
  const caption=node("div","rq-step-head"),view=node("section","rq-book");
  const find=node("input","rq-run-search");
  find.type="search";find.placeholder="Название, дата или ID хода";
  find.setAttribute("aria-label","Найти ход");find.autocomplete="off";find.spellcheck=false;
  const refresh=action("↻","Обновить ходы",()=>{void list("")},"rq-refresh");
  const more=button("Более ранние ходы",()=>{if(cursor)void list(cursor)},"rq-more");
  const back=button("‹ Все ходы",()=>{catalog.classList.remove("select-step");restoreList()},"rq-up");
  const listState=node("span","rq-list-state");
  sidebar.append(find,refresh);runs.append(sidebar,runList,listState,more);
  steps.append(back,caption,stepList);catalog.append(runs,steps);dialog.append(head,catalog,view);
  let recent:Run[]=[],cursor="",selected="",selectedSteps:Step[]=[],partial=false;
  let current:RequestData|undefined,target:Pick|undefined,latest:Live={state:"unknown"};
  let doc:ReturnType<typeof documentView>|undefined;
  let shownSteps:Step[]=[],watchTimer=0,watchId=0;
  const bookmarks=new Map<string,Place>(),prefs={size:18,literal:false};
  const jobs=new Map<string,AbortController>();
  const alive=()=>dialog.open&&dialog.isConnected;
  function cancel(key:string){jobs.get(key)?.abort();jobs.delete(key)}
  function job(key:string,ms=14000){
    cancel(key);const ctrl=new AbortController();jobs.set(key,ctrl);
    const timer=window.setTimeout(()=>ctrl.abort(),ms);
    return {signal:ctrl.signal,current:()=>alive()&&jobs.get(key)===ctrl,
      finish:()=>{clearTimeout(timer);if(jobs.get(key)===ctrl)jobs.delete(key)}};
  }
  function stop(){
    ++watchId;clearTimeout(watchTimer);
    for(const key of jobs.keys())cancel(key);
  }
  const entry=(run:string)=>recent.find(x=>x.id===run)??{id:run,kind:"work"};
  const key=(p:Pick)=>p.run+"/"+p.call;
  const isLive=()=>latest.state==="live"&&!!latest.run&&!!latest.call;
  const picked=()=>!!target&&latest.run===target.run&&latest.call===target.call;
  function unload(){
    if(current&&doc&&!view.hidden){const pos=doc.place();if(pos)bookmarks.set(current.run+"/"+current.call_id,pos)}
    doc?.destroy();doc=undefined;current=undefined;
    view.replaceChildren();ret.hidden=true;
  }
  function message(host:HTMLElement,text:string,again?:()=>void){
    const el=node("div","rq-empty");el.append(node("p","",text));el.setAttribute("role","status");
    if(again)el.append(button("Повторить",again));
    host.replaceChildren(el);
  }
  function lock(){
    stop();unload();recent=[];selectedSteps=[];shownSteps=[];selected="";target=undefined;
    latest={state:"unknown"};cursor="";bookmarks.clear();runList.replaceChildren();stepList.replaceChildren();caption.replaceChildren();
    find.value="";name.textContent="Запрос к модели";status.textContent="Нет доступа";
    row.hidden=catalog.hidden=home.hidden=focus.hidden=take.hidden=true;view.hidden=false;
    dialog.classList.remove("rq-focus","rq-covered");
    message(view,"Сначала нужно проверить доступ.",()=>{void start()});
  }
  function state(){
    const same=isLive()&&picked();
    const browsing=!catalog.hidden;
    status.dataset.live=String(same&&!browsing);
    status.textContent=latest.state==="unknown"?"Не проверено":latest.state==="changing"?"Смена хода":
      same&&!browsing?"Текущий":browsing&&isLive()?"":"Архив";
    take.hidden=!isLive()||(!browsing&&same);
    if(browsing&&isLive())take.textContent="Читать текущий";else take.textContent="К текущему";
  }
  function syncStep(){
    const idx=shownSteps.findIndex(s=>s.call===target?.call);
    const s=shownSteps[idx];
    prev.disabled=idx<1;next.disabled=idx<0||idx>=shownSteps.length-1;
    which.textContent=s?label(s)+(s.step==null?"":" из "+shownSteps.length)+" · "+time(s.at)+
      ((current?.fallback??s.fallback)?" · замена":"")+"  ▾":"Шаги хода  ▾";
    which.title=s?[outcome(s),s.model,s.seq?"Событие №"+s.seq:""].filter(Boolean).join(" · "):"Выбрать шаг хода";
  }
  function side(delta:number){
    if(!target)return;
    const idx=shownSteps.findIndex(s=>s.call===target!.call);
    const dest=shownSteps[idx+delta];
    if(idx>=0&&dest)void open(target.run,dest.call,shownSteps);
  }
  function showReader(){
    catalog.hidden=true;view.hidden=false;ret.hidden=true;
    row.hidden=home.hidden=false;focus.hidden=!current;
    name.textContent=target?stamp(target.run):"Запрос к модели";
    name.title=target?title(entry(target.run)):"";
    syncStep();state();
  }
  function resume(){
    if(current&&target){showReader();if(picked()&&latest.fallback&&!current.fallback)void open(target.run,target.call)}
  }
  function restoreList(){
    runList.querySelector("[aria-current]")?.scrollIntoView({block:"nearest"});
  }
  function browse(atStep:boolean){
    cancel("entry");
    if(!current)target=undefined;
    refresh.disabled=more.disabled=jobs.has("list");
    dialog.classList.remove("rq-focus");
    if(current&&doc){const pos=doc.place();if(pos)bookmarks.set(current.run+"/"+current.call_id,pos)}
    view.hidden=true;catalog.hidden=false;row.hidden=home.hidden=focus.hidden=true;
    ret.hidden=!current;name.textContent="Запрос к модели";name.title="";
    catalog.classList.toggle("select-step",atStep);state();
    if(target)selected=target.run;
    if(atStep)find.value="";
    drawRuns();restoreList();
    if(!recent.length&&!jobs.has("list"))void list("");
    if(selected&&(atStep||!compact()))void selectRun(selected,atStep);
  }
  function drawRuns(){
    const frag=document.createDocumentFragment(),term=find.value.trim().toLocaleLowerCase("ru");
    const results=recent.filter(r=>[stamp(r.id),r.id,title(r),r.room,kind(r)].join(" ").toLocaleLowerCase("ru").includes(term));
    const exact=find.value.trim();
    if(!results.length&&/^run-\d{8}T\d{6,}Z?-[0-9a-f]{8}$/.test(exact)){
      const direct=button("",()=>{void selectRun(exact,true)},"rq-run");
      direct.dataset.id=exact;
      direct.append(node("strong","","Найти точный ход"),node("small","",exact));
      frag.append(direct);
    }
    for(const r of results){
      const b=button("",()=>{void selectRun(r.id,true)},"rq-run");
      b.title=r.id;b.dataset.id=r.id;
      if(selected===r.id)b.setAttribute("aria-current","true");
      const live=isLive()&&latest.run===r.id;
      const meta=node("span","rq-run-meta");
      meta.append(node("time","",stamp(r.id)),node("small",live?"rq-active":"",live?"Сейчас":kind(r)));
      b.append(meta,node("strong","",title(r)));
      if(r.room&&r.room!==title(r))b.append(node("span","rq-room",r.room));
      frag.append(b);
    }
    runList.replaceChildren(frag);
    if(!runList.childElementCount)message(runList,term?"Среди загруженных ходов совпадений нет.":"Пока нет сохранённых ходов.");
    listState.textContent=term?"Найдено "+results.length+" из "+recent.length:"";
    listState.hidden=!term;more.hidden=!cursor;
  }
  function drawSteps(){
    const r=entry(selected);
    caption.replaceChildren(node("div","rq-subtitle",stamp(r.id)+" · "+kind(r)),node("h2","",title(r)));
    const id=node("span","rq-run-id",r.id);caption.append(id);
    if(partial)caption.append(node("p","rq-notice","Доступен конец журнала. Вместо номера шага показан номер события."));
    const frag=document.createDocumentFragment();
    selectedSteps.forEach(s=>{
      const b=button("",()=>void open(r.id,s.call,selectedSteps),"rq-step");
      const live=isLive()&&latest.run===selected&&latest.call===s.call;
      if(target?.run===r.id&&s.call===target.call)b.setAttribute("aria-current","true");
      b.disabled=!!s.reason;b.dataset.call=s.call;b.title=s.call;
      const left=node("div","rq-number");left.append(node("strong","",label(s)),node("time","",time(s.at)));
      const main=node("div","rq-summary");
      main.append(node("strong",live?"rq-active":"",(live?"Сейчас · ":"")+outcome(s)+(s.fallback?" · замена":"")));
      const parts=[s.model,s.messages!=null?num(s.messages)+" сообщ.":"",s.bytes?num(Math.ceil(s.bytes/1024))+" КБ":"",
        s.step!=null&&s.seq?"№"+s.seq:""];
      main.append(node("span","",parts.filter(Boolean).join(" · ")));
      b.append(left,main,node("span","rq-chevron",s.reason?"":"›"));frag.append(b);
    });
    stepList.replaceChildren(frag);
    if(!selectedSteps.length)message(stepList,"В этом ходе пока нет записанных шагов модели.",()=>void selectRun(selected,true));
    stepList.scrollTop=0;
    stepList.querySelector("[aria-current]")?.scrollIntoView({block:"nearest"});
  }
  async function getSteps(run:string,signal:AbortSignal){
    const reply=await read<Index>(index+"?run="+encodeURIComponent(run),signal);
    if(reply.run!==run)throw Error("run");
    const rows=reply.steps??reply.calls.map((s,i)=>({...s,step:i+1}));
    if(new Set(rows.map(s=>s.call)).size!==rows.length)throw Error("ambiguous");
    return {rows,partial:!!reply.partial};
  }
  async function selectRun(id:string,enter:boolean){
    const work=job("steps");selected=id;selectedSteps=[];find.blur();
    if(enter)catalog.classList.add("select-step");
    for(const b of runList.querySelectorAll<HTMLElement>("[data-id]")){
      if(b.dataset.id===id)b.setAttribute("aria-current","true");else b.removeAttribute("aria-current");
    }
    caption.replaceChildren();message(stepList,"Читаю шаги хода…");
    try{
      const result=await getSteps(id,work.signal);
      if(!work.current()||selected!==id)return;
      selectedSteps=result.rows;partial=result.partial;drawSteps();
    }catch(error){
      if(!work.current())return;
      if(denied(error))return lock();
      message(stepList,"Не удалось сверить шаги хода.",()=>void selectRun(id,true));
    }finally{work.finish()}
  }
  async function list(before:string){
    const work=job("list");refresh.disabled=more.disabled=true;
    if(!before&&!recent.length)message(runList,"Читаю ходы…");
    try{
      const page=await read<Page>(index+(before?"?before="+encodeURIComponent(before):""),work.signal);
      if(!work.current())return;
      const joined=before?[...recent,...page.runs]:page.runs;
      recent=Array.from(new Map(joined.map(r=>[r.id,r])).values());
      cursor=page.before||"";
      if(!selected)selected=latest.run||recent[0]?.id||"";
      drawRuns();
      if(before){
        const ids=new Set(page.runs.map(r=>r.id));
        const first=Array.from(runList.querySelectorAll<HTMLElement>("[data-id]")).find(b=>ids.has(b.dataset.id||""));
        if(first)runList.scrollTop=first.offsetTop;
      }
      if(!before&&selected&&!catalog.hidden&&!jobs.has("steps")&&(!compact()||catalog.classList.contains("select-step")))
        void selectRun(selected,false);
      if(!selected&&!recent.length)stepList.replaceChildren();
    }catch(error){
      if(!work.current())return;
      if(denied(error))return lock();
      if(!recent.length)message(runList,"Не удалось загрузить ходы.",()=>void list(""));
      else{listState.hidden=false;listState.textContent="Не удалось обновить список. Повтори."}
    }finally{if(work.current())refresh.disabled=more.disabled=false;work.finish()}
  }
  async function open(run:string,call:string,rows?:Step[],requireFallback=false){
    cancel("steps");const work=job("entry",20000);
    dialog.classList.remove("rq-focus");unload();target={run,call};selected=run;
    shownSteps=rows||[];showReader();
    message(view,requireFallback?"Вход заменён. Сверяю новую запись…":"Читаю запрос этого шага…");
    const retry=()=>void open(run,call,undefined,requireFallback);
    try{
      const matching=rows??(await getSteps(run,work.signal)).rows;
      if(!work.current())return;
      shownSteps=matching;
      syncStep();
      const step=shownSteps.find(s=>s.call===call);
      if(!step||step.reason){
        message(view,step?.reason==="large"?"Запрос больше лимита на этом устройстве.":"В доступной части журнала нет входа этого шага.",retry);return;
      }
      const data=await read<RequestData>("/api/run/"+encodeURIComponent(run)+"/request?call="+encodeURIComponent(call),work.signal);
      if(!work.current())return;
      if(data.run!==run||data.call_id!==call)throw Error("identity");
      if(!data.available||!data.verified){
        message(view,data.reason==="integrity"?"Контрольная сумма не совпала. Текст скрыт.":data.reason==="changing"?
          "Запись меняется. Перечитай этот шаг.":data.reason==="large"?"Запрос больше лимита на этом устройстве.":"Не удалось проверить запись шага.",retry);return;
      }
      if((requireFallback||step.fallback||(picked()&&latest.fallback))&&!data.fallback){
        message(view,"Жду подтверждения замены входа.",retry);return;
      }
      current=data;focus.hidden=false;state();syncStep();
      doc=documentView(view,data,prefs,bookmarks.get(key(target!)));
    }catch(error){
      if(!work.current())return;
      if(denied(error))return lock();
      current=undefined;
      message(view,"Не удалось прочитать запрос. Проверь подключение и доступ.",retry);
    }finally{work.finish()}
  }
  async function watch(){
    const mine=++watchId,work=job("watch",6500);
    try{
      const live=await read<Live>(index+"?watch=1",work.signal);
      if(!work.current())return;
      const previous=latest.run;
      const changed=latest.run!==live.run||latest.call!==live.call||latest.fallback!==live.fallback;
      latest=live;dialog.classList.remove("rq-covered");
      if(changed&&!catalog.hidden){
        if(recent.length)drawRuns();
        if(selected&&(selected===live.run||selected===previous)&&!jobs.has("steps")&&(!compact()||catalog.classList.contains("select-step")))
          void selectRun(selected,false);
      }
      if(picked()&&latest.fallback&&current&&!current.fallback){
        if(catalog.hidden)void open(current.run,current.call_id,undefined,true);
        else{unload();target=undefined}
      }
    }catch(error){
      if(!work.current())return;
      if(denied(error)||dialog.classList.contains("rq-covered"))return lock();
      latest={state:"unknown"};
    }finally{
      work.finish();
      if(mine===watchId&&alive()){
        state();clearTimeout(watchTimer);
        if(!document.hidden)watchTimer=window.setTimeout(()=>void watch(),isLive()?2500:6000);
      }
    }
  }
  async function start(){
    void watch();
    if(pick)void open(pick.run,pick.call);else browse(false);
  }
  const visible=async()=>{
    if(document.hidden){stop();dialog.classList.add("rq-covered");return}
    if(!alive())return;
    await watch();
    if(!alive()||document.hidden||dialog.classList.contains("rq-covered"))return;
    if(!catalog.hidden){
      if(!recent.length)void list("");
      else if(selected&&!selectedSteps.length)void selectRun(selected,false);
    }else if(!current&&target&&!jobs.has("entry"))void open(target.run,target.call);
  };
  find.oninput=()=>{drawRuns();runList.scrollTop=0};
  find.onkeydown=e=>{
    if(e.key==="Enter"&&runList.querySelectorAll(".rq-run").length===1){
      e.preventDefault();runList.querySelector<HTMLButtonElement>(".rq-run")?.click();
    }
  };
  dialog.oncancel=e=>{
    if(!catalog.hidden&&catalog.classList.contains("select-step")&&compact()){e.preventDefault();back.click()}
    else if(!catalog.hidden&&current){e.preventDefault();resume()}
    else if(catalog.hidden&&doc?.closeMenus())e.preventDefault();
  };
  dialog.onkeydown=e=>{
    e.stopPropagation();
    if(catalog.hidden&&doc&&(e.ctrlKey||e.metaKey)&&e.code==="KeyF"){
      e.preventDefault();dialog.classList.remove("rq-focus");doc.search();
    }
    if(catalog.hidden&&e.altKey&&(e.key==="ArrowLeft"||e.key==="ArrowRight")){
      e.preventDefault();side(e.key==="ArrowLeft"?-1:1);
    }
  };
  dialog.onclose=()=>{stop();document.removeEventListener("visibilitychange",visible);unload();dialog.remove()};
  document.addEventListener("visibilitychange",visible);
  document.body.append(dialog);dialog.showModal();void start();
}
