import { el } from "../../ui-kit/dom";
import { md } from "../../ui-kit/text";
import { forgePanel } from "../../ui-kit/window/views/forge-panel";
import "./forge.css";

type Read = <T>(path:string, body?:unknown, signal?:AbortSignal)=>Promise<T>;
interface Fact { kind:string; item:string; status:string; execution:string; verdict:string; shown:boolean; decided:boolean }
interface Work {
  phase:string; author:string; updated:string; delivery:string; revision:number; waiting:number;
  decision?:{action:string; at?:string; reason?:string; basis?:Fact[]};
  results:Fact[]; result_count:number; waits:{kind:string; item:string}[]; findings:number; failed:number;
}
interface Team {
  id:string; title:string; updated:string; status:string; kind:string; running?:number; queued?:number;
  linked:boolean; unverified?:boolean; work?:Work;
}
interface Page { items:Team[]; skipped:number; more:string; linked_more:boolean }
interface Case extends Team {
  actors:{kind:string; id:string; status:string; reason:string}[]; skipped:number; parent?:string;
  reviews:{id:string; created:string; team?:string; checks?:string; critics:string[]}[];
}
interface Report {
  id:string; task:string; unavailable:number;
  records:{id:string; verdict:string; count:number; notes:{file:string; reason:string}[]}[];
}
type Place = {name:"cases"|"case"|"report"|"team"|"archive"|"agenda"|"board"; id?:string; review?:string};
type Agenda = {total:number; active:Array<{goal?:string; target?:string; kind:string; when?:string; recur?:string; status:string}>};
const STATUS:Record<string,string> = {
  blocked:"Приостановлено", deferred:"Отложено", dropped:"Снято", uncertain:"Нужна сверка", ready:"Есть результат",
  active:"Открыто", submitted:"На приёмке", running:"В работе", queued:"В очереди", paused:"На паузе",
  waiting:"Ожидание", pending:"В очереди", succeeded:"Выполнено", completed:"Завершено", done:"Завершено",
  passed:"Пройдено", passed_with_skips:"С пропусками", stalled:"Не завершено", timed_out:"Время вышло",
  failed:"Сбой", error:"Ошибка", lost:"Связь потеряна", abandoned:"Оставлено", cancelled:"Отменено",
  canceled:"Отменено", stopped:"Остановлено", stop_pending:"Остановка не подтверждена", stale:"Устарело",
  insufficient:"Недостаточно данных", findings:"Есть замечания", clear:"Без замечаний", observed:"Получено",
  starting:"Запуск", finishing:"Завершение", closed:"Закрыто", skipped:"Пропущено"
};
const STATE:Record<string,string> = {
  block:"Приостановила", defer:"Отложила", drop:"Сняла", resume:"Возобновила", finish:"Завершила",
  continue:"Продолжила", unverified:"Решение не подтверждено"
};
const DELIVERY:Record<string,string> = {
  ready:"К передаче", reserved:"Ход назначен", presented:"Показан в ходе", settled:"Завершена",
  needs_reconciliation:"Нужна сверка", retryable:"Можно повторить", idle:"Нет отправки"
};
const KIND:Record<string,string> = {
  worker:"Исполнитель", review:"Рецензия", process:"Процесс", verification:"Проверка", verify:"Проверка",
  agents:"Исполнитель", verifications:"Проверка", processes:"Процесс", window:"Окно", wake:"Пробуждение",
  message:"Доставка", note:"Записка", email:"Письмо"
};
const REASON:Record<string,string> = {
  provider_route_changed:"Сменился маршрут модели", provider_refused:"Модель отказалась", provider_blocked:"Блокировка у провайдера",
  iteration_limit:"Лимит шагов", timeout:"Истекло время", incomplete:"Нет итогового ответа",
  max_tokens:"Лимит токенов", empty_response:"Пустой ответ", torn_response:"Ответ оборвался"
};
const button = (text:string, action:()=>void, cls="fc-link")=>{
  const b=el("button",cls,text); b.type="button"; b.addEventListener("click",action); return b;
};
const label = (v:string)=>STATUS[v] || "Не подтверждено";
const when = (v?:string)=>v && Number.isFinite(Date.parse(v)) ? new Date(v).toLocaleString("ru-RU",
  {day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"}) : "";
const note = (text:string)=>el("p","fc-note",text);
const heading = (text:string)=>el("h3","fc-heading",text);
const line = (left:string,right:string)=>{
  const row=el("div","fc-line"); row.append(el("span","",left),el("strong","",right));return row;
};
function badge(state:string) {
  const tag=el("span","fc-tag",label(state));
  tag.dataset.tone=["blocked","failed","error","stop_pending","uncertain","findings","lost"].includes(state) ? "warn"
    : ["ready","running","passed","clear","succeeded"].includes(state) ? "good" : "";
  return tag;
}
function state(t:Team) { return t.work?.phase || (t.linked ? "unknown" : t.running ? "running" : t.queued ? "queued" : t.status); }
function brief(t:Team) {
  const w=t.work;
  if(t.unverified) return "Карточка не прошла сверку";
  const basis=w?.decision?.basis||[];
  if(w && ["blocked","deferred"].includes(w.author)){
    if(basis.some(r=>r.verdict==="findings"))return "Критики нашли замечания";
    if(basis.some(r=>r.kind==="worker" && ["error","failed"].includes(r.execution)))return "Исполнитель завершил работу со сбоем";
  }
  return [t.running && ("Работают · "+t.running), t.queued && ("В очереди · "+t.queued),
    w?.waiting && (w.waits?.length===1 && w.waiting===1 ? "Ожидание · "+(KIND[w.waits[0].kind]||"ответ").toLowerCase() : "Ожидается · "+w.waiting), w?.findings && ("С замечаниями · "+w.findings),
    w?.failed && ("Сбои · "+w.failed), w && !w.failed && !w.findings && w.result_count && ("Результаты · "+w.result_count)
  ].filter(Boolean).join("   ·   ");
}
function priority(t:Team) {
  if(t.running)return 0;
  if(t.work && !["dropped","done"].includes(t.work.phase))return 1;
  return ["active","submitted","queued","waiting"].includes(state(t)) ? 2 : 3;
}
const path="/api/phone/forge/tasks?view=";

/** One selected screen owns reads and timers. No hidden polling or persistent task contents. */
export function mountForge(screen:HTMLElement, request:Read, scope:()=>string) {
  const home=el("section","fc"), head=el("header","fc-top"), tabs=el("nav","fc-tabs");
  const content=el("div","fc-content"), status=el("div","fc-status"), clock=el("span","fc-clock");
  const reload=button("Обновить",()=>void load(true),"fc-refresh");
  const stack:{place:Place; y:number}[]=[];
  const owner=scope();
  let place:Place={name:"cases"}, paused=document.hidden, closed=false, serial=0, timer=0, deadline=0;
  let controller:AbortController|undefined, panel:ReturnType<typeof forgePanel>|undefined;
  let page:Page|undefined, filter="", previous="", restore=0;
  status.setAttribute("role","status");
  tabs.setAttribute("aria-label","Задачи");
  home.append(head,tabs,status,content);
  screen.replaceChildren(home);

  function cancel(){
    serial++;controller?.abort();window.clearTimeout(timer);window.clearTimeout(deadline);
    panel?.stop();reload.disabled=false;
  }
  function back(){
    const row=stack.pop(); if(!row)return false;
    move(row.place,row.y); return true;
  }
  function go(next:Place){
    stack.push({place,y:screen.scrollTop});move(next,0);
  }
  function move(next:Place,y:number){
    cancel();panel=undefined;previous="";place=next;restore=y;
    status.replaceChildren();clock.textContent="";content.replaceChildren();screen.scrollTop=0;
    const sub=stack.length>0;
    head.replaceChildren(sub ? button("‹ Назад",back,"fc-back") : el("h2","","Forge"),clock,reload);
    tabs.hidden=sub;
    tabs.replaceChildren();
    for (const [id,text] of [["cases","Дела"],["archive","Команды"],["agenda","Расписание"],["board","Доска"]] as const){
      const b=button(text,()=>{stack.length=0;move({name:id},0)},"fc-tab");
      b.setAttribute("aria-current",String(place.name===id));tabs.append(b);
    }
    const legacy=place.name==="archive"||place.name==="team";
    reload.hidden=legacy;
    if(legacy){
      const box=el("div","phone-actions");
      if(place.id)content.append(note(place.id));
      else content.append(note("Все исполнители и архив. Первая сверка может занять несколько секунд."));
      content.append(box);
      const target=place.id;
      panel=forgePanel(box,<T>(url:string,signal:AbortSignal,body?:unknown)=>{
        const route=target&&url.startsWith("/api/forge/tasks?")
          ? path+"team&task_id="+encodeURIComponent(target) : url.replace("/api/forge/","/api/phone/forge/");
        return request<T>(route,body,signal);
      },3500,{compact:true,readOnly:true,recovery:true,collapsed:!target,single:!!target,scope});
      if(!paused)panel.start();
      return;
    }
    if(place.name==="cases"&&page)drawCases(page);
    void load();
  }

  function tile(item:Team){
    const node=button("",()=>go({name:"case",id:item.id}),"fc-tile");
    node.dataset.id=item.id;
    const top=el("div","fc-meta");
    top.append(badge(state(item)),el("span","",when(item.work?.updated || item.updated)),el("span","fc-arrow","›"));
    node.append(top,el("strong","fc-title",item.title||item.id));
    const facts=brief(item);
    if(facts)node.append(el("span","fc-facts",facts));
    if(item.work){
      const foot=el("span","fc-foot");
      foot.append(el("span","","Пракс · "+(STATE[item.work.decision?.action||""]||"Нет решения")),
        el("span","","Доставка · "+(DELIVERY[item.work.delivery]||"Неясно")));
      node.append(foot);
    } else node.append(el("span","fc-id",item.id));
    return node;
  }
  function drawCases(data:Page){
    const search=el("input","fc-search"), list=el("div","fc-list");
    search.type="search";search.placeholder="Найти дело или ввести ID";
    search.setAttribute("aria-label","Найти дело");search.value=filter;search.autocomplete="off";
    const paint=()=>{
      const q=filter.trim().toLowerCase();list.replaceChildren();
      const rows=data.items.filter(t=>(t.id+" "+t.title).toLowerCase().includes(q)).sort((a,b)=>priority(a)-priority(b));
      for(const pin of [true,false]){
        const selected=rows.filter(t=>(priority(t)<3)===pin);
        if(!selected.length)continue;
        const group=el("div",pin?"fc-focus":"fc-recent");
        group.append(...selected.map(tile));
        list.append(heading((pin?"Открытые дела":"Недавние команды")+" · "+selected.length),group);
      }
      if(!rows.length && /^[hw]?code-[0-9a-f]{8}$/.test(q))
        list.append(button("Открыть "+q,()=>go({name:"case",id:q})));
      else if(!rows.length)list.append(note(q?"В загруженных делах совпадений нет.":"Дел пока нет."));
      if(data.skipped||data.linked_more)list.append(note("Часть записей не вошла в подборку. Все исполнители доступны в «Командах»."));
      if(data.more)list.append(button("Показать ещё",()=>void load(true,data.more),"fc-more"));
    };
    search.addEventListener("input",()=>{filter=search.value;paint()});
    paint();content.replaceChildren(search,list);
  }
  function drawCase(t:Case){
    const w=t.work;
    const info=el("section","fc-info");
    const top=el("div","fc-meta");top.append(badge(state(t)),el("span","fc-id",t.id),el("span","",when(w?.updated||t.updated)));
    info.append(top,el("h2","fc-detail-title",t.title||"Команда Forge"));
    if(t.parent)info.append(button("Исходное дело →",()=>go({name:"case",id:t.parent})));
    if(t.unverified)info.append(note("Не удалось сверить состояние дела. Решение и доставка неизвестны."));
    if(w){
      const choice=w.decision;
      info.append(line("Решение Пракс",choice?STATE[choice.action]||"Не подтверждено":"Не записано"));
      if(choice?.at) info.append(note(when(choice.at)));
      if(choice?.reason)info.append(el("p","fc-reason",choice.reason));
      if(choice?.basis?.length){
        const evidence=el("div","fc-basis");
        evidence.append(el("strong","","Что Пракс учла"));
        for(const r of choice.basis){
          const text=(KIND[r.kind]||"Результат")+" · "+label(r.verdict||r.status).toLowerCase();
          if(r.verdict==="findings" && t.reviews.some(v=>v.id===r.item && v.team))
            evidence.append(button(text+" →",()=>go({name:"report",id:t.id,review:r.item})));
          else evidence.append(el("span","",text));
        }
        info.append(evidence);
      }else if(!choice?.reason && ["blocked","deferred"].includes(w.author))
        info.append(note("Подробности решения недоступны на этом устройстве."));
      info.append(line("Доставка результата",DELIVERY[w.delivery]||"Не подтверждена"));
      if(w.delivery==="settled" && !["done","dropped"].includes(w.phase))
        info.append(note("Передача закончена. Само дело остаётся открытым."));
      if(w.waiting){
        info.append(line("Ожидается",String(w.waiting)));
        for(const wait of w.waits)info.append(note((KIND[wait.kind]||"Ответ")+" · "+wait.item));
      }
    }
    const body=el("div","fc-body");body.append(info);
    if(t.reviews.length||t.skipped){
      body.append(heading("Проверки · "+t.reviews.length));
      for(const review of t.reviews){
        const block=el("article","fc-review");
        const result=w?.results.find(r=>r.item===review.id);
        block.append(line(when(review.created)||"Рецензия",result?.verdict?label(result.verdict):"Нет сводного итога"));
        block.append(note(review.id));
        if(review.team){
          block.append(button(result?.verdict==="findings"?"Читать замечания →":"Отчёты критиков →",
            ()=>go({name:"report",id:t.id,review:review.id})));
          block.append(button("Критики · "+review.critics.length,()=>go({name:"team",id:review.team})));
        }
        if(review.checks)block.append(button("Тесты →",()=>go({name:"case",id:review.checks})));
        body.append(block);
      }
      if(t.skipped)body.append(note("Не показаны проверки без подтверждённой связи или за пределами списка · "+t.skipped));
    }
    if(w?.results.length){
      body.append(heading("Результаты · "+w.result_count));
      if(w.results.length<w.result_count)body.append(note("Последние "+w.results.length+" записей"));
      for(const r of w.results.slice().reverse()){
        const row=el("div","fc-result");
        row.append(line(KIND[r.kind]||"Результат",label(r.verdict||r.status)),
          note([r.item,r.shown?"показан":"нет подтверждения показа",r.decided?"учтён в решении":""].filter(Boolean).join(" · ")));
        body.append(row);
      }
    }
    body.append(heading("Исполнение"),line("Команда Forge",label(t.status)));
    if(t.actors.some(a=>a.kind==="agents"))body.append(button("Исполнители, шаги и ответы →",()=>go({name:"team",id:t.id})));
    for(const kind of ["agents","verifications","processes"]){
      const rows=t.actors.filter(a=>a.kind===kind);if(!rows.length)continue;
      const group=el("details","fc-group");
      group.open=kind!=="processes";
      group.append(el("summary","",({agents:"Исполнители",verifications:"Тесты",processes:"Процессы"} as Record<string,string>)[kind]+" · "+rows.length+(rows.length===24?"+":"")));
      for(const a of rows){
        group.append(line(a.id,label(a.status)));
        if(REASON[a.reason])group.append(note(REASON[a.reason]));
      }
      body.append(group);
    }
    content.replaceChildren(body);
  }
  function drawReport(data:Report){
    const body=el("div","fc-body");
    body.append(heading("Замечания критиков"),note(data.id));
    for(const record of data.records){
      body.append(line(record.id,label(record.verdict)));
      for(const finding of record.notes){
        const card=el("article","fc-finding");
        if(finding.file)card.append(el("strong","",finding.file));
        card.append(el("p","",finding.reason));body.append(card);
      }
      if(record.notes.length<record.count)body.append(note("Показано "+record.notes.length+" из "+record.count+"."));
    }
    if(data.unavailable||!data.records.length)body.append(note("Часть отчётов отсутствует или не прошла сверку с проверяемой версией."));
    content.replaceChildren(body);
  }
  function drawAgenda(data:Agenda){
    const block=el("div","fc-body");
    block.append(heading("Намеченное · "+data.active.length+" из "+data.total));
    if(!data.active.length)block.append(note("Пока ничего не намечено."));
    for(const row of data.active){
      const box=el("article","fc-review");
      box.append(line(KIND[row.kind]||row.kind||"Событие",when(row.when)||row.when||""),
        el("p","",row.goal||""),note([row.status,row.target,row.recur&&"Повтор · "+row.recur].filter(Boolean).join(" · ")));
      block.append(box);
    }
    content.replaceChildren(block);
  }
  async function load(force=false,before=""){
    if(closed||paused||owner!==scope()||panel)return;
    if(!force && content.querySelector("input:focus")){
      timer=window.setTimeout(()=>void load(),3500);return;
    }
    cancel();const mine=serial;
    const valid=()=>mine===serial&&!closed&&!paused&&owner===scope()&&home.isConnected;
    const selected=place;
    const {name,id,review}=selected;
    const route=name==="agenda"||name==="board" ? "/api/"+name : path+name
      +(id?"&task_id="+encodeURIComponent(id):"")+(review?"&review_id="+encodeURIComponent(review):"")
      +(before?"&before="+encodeURIComponent(before):"");
    controller=new AbortController();
    deadline=window.setTimeout(()=>controller?.abort(),12000);
    if(!content.childElementCount||force)status.textContent="Загружаю…";
    reload.disabled=true;
    let interval=name==="cases"?10000:0;
    try{
      const data=await request<Page|Case|Report|Agenda|{board:string}>(route,undefined,controller.signal);
      if(!valid())return;
      const stamp=JSON.stringify(data);
      if(name==="cases"){
        const newPage=data as Page;
        if(!Array.isArray(newPage.items))throw Error();
        const known=new Set(newPage.items.map(t=>t.id));
        if(before && page)page={...newPage,items:[...page.items,...newPage.items.filter(t=>!page!.items.some(old=>old.id===t.id))]};
        else{
          const tail=page?.items.filter(t=>!known.has(t.id)&&extra.has(t.id))||[];
          page=tail.length ? {...newPage,items:[...newPage.items,...tail],more:page!.more} : newPage;
        }
        if(before)newPage.items.forEach(t=>extra.add(t.id));
        if(previous!==stamp||before)drawCases(page);
        if(newPage.items.some(t=>t.running||t.queued||t.work?.waiting||t.status==="active"))interval=4000;
      }else if(name==="case"){
        const t=data as Case;
        if(t.id!==id||!Array.isArray(t.actors))throw Error();
        if(previous!==stamp)drawCase(t);
        interval=t.running||t.queued||t.work?.waiting||t.status==="active"?4000:15000;
      }else if(name==="report"){
        const report=data as Report;if(report.task!==id||report.id!==review)throw Error();
        drawReport(report);
      }else if(name==="agenda")drawAgenda(data as Agenda);
      else {
        const board=el("article","card md");board.innerHTML=md((data as {board:string}).board||"Доска пуста.");
        content.replaceChildren(heading("Доска"),board);
      }
      previous=stamp;
      if(restore){screen.scrollTop=restore;restore=0}
      clock.textContent=new Date().toLocaleTimeString("ru-RU");
      status.replaceChildren();
    }catch(error){
      if(!valid())return;
      if(error instanceof Error && error.message==="нет доступа"){
        page=undefined;extra.clear();content.replaceChildren();previous="";clock.textContent="";
      }
      status.replaceChildren(note(content.childElementCount?"Нет обновления. На экране предыдущие данные.":"Не удалось прочитать раздел."),
        button("Повторить",()=>void load(true,before)));
      if(before)interval=0;
    }finally{
      if(valid()){
        window.clearTimeout(deadline);reload.disabled=false;
        if(interval)timer=window.setTimeout(()=>void load(),interval);
      }
    }
  }
  const extra=new Set<string>();
  move(place,0);
  return {
    back,
    pause(){paused=true;cancel()},
    resume(){if(closed||!paused)return;paused=false;if(panel)panel.start();else void load()},
    close(){closed=true;cancel();home.remove();page=undefined;stack.length=0},
  };
}
