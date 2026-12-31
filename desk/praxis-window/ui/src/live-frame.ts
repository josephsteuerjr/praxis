import { api, bytes, el, go } from "./core";
import "./live-frame.css";
import { openRequestBook } from "../../ui-kit/request-book";

type Frame = {
  state:"idle"|"unknown"|"changing"|"live"; run?:string; call?:string; seq?:number;
  at?:string; stage?:"preparing"|"generating"|"completed"|"failed";
  input?:boolean; fallback?:boolean; messages?:number; tools?:number; bytes?:number;
  reused?:number; history?:number; argument_bytes?:number;
  usage?:{in?:number; cache_read?:number; out?:number};
};

const num=(n:number)=>n.toLocaleString("ru-RU");
const stages={preparing:"Готовит вход",generating:"Ждёт ответ модели",completed:"Вызов завершён",failed:"Ошибка вызова"};

/** Single sampler shared by the main view and the narrow activity panel. */
export function frameMonitor(){
  const root=el("section","live-frame");
  root.setAttribute("aria-label","Живой кадр");
  const head=el("div","lf-head"), title=el("strong","lf-title","Живой кадр"), stage=el("span","lf-stage");
  const jump=el("button","lf-jump","Приборы"), detail=el("div","lf-detail");
  jump.type="button";stage.setAttribute("role","status");
  const reader=el("button","lf-read","Читать кадр →");reader.type="button";
  reader.onclick=()=>{
    const pick=current?.run&&current.call&&(current.input||current.fallback)?{run:current.run,call:current.call}:undefined;
    openRequestBook(api,pick);
  };
  head.append(title,stage,jump,reader);root.append(head,detail);
  let version=0, timer=0, timeout=0, current:Frame|undefined, controller:AbortController|undefined;
  jump.onclick=()=>{
    if(current?.run && current.call && current.input)go("instruments",{run:current.run,call:current.call});
  };
  function paint(f?:Frame){
    current=f;
    reader.textContent=f?.state==="live"&&(f.input||f.fallback)?"Читать кадр →":"Архив кадров →";
    root.dataset.state=f?.state||"loading";
    jump.hidden=!(f?.state==="live" && f.call && f.input && !f.fallback);
    detail.replaceChildren();
    if(!f || f.state!=="live" || !f.run || !f.call){
      stage.textContent=!f?"Проверяю ход…":f.state==="idle"?"Сейчас нет активного хода"
        :f.state==="live"?"В этом ходе пока нет вызова модели":f.state==="changing"?"Кадр меняется…":"Не удалось проверить ход";
      return;
    }
    stage.textContent=f.stage?stages[f.stage]:"Вызов модели";
    const facts=el("div","lf-facts");
    const time=f.at ? new Date(f.at).toLocaleTimeString("ru-RU"):"";
    const id=el("span","lf-id",[time,"Ход "+f.run.slice(-8),"Вызов "+f.call.slice(-6)].filter(Boolean).join(" · "));
    id.title=f.run+" · "+f.call;
    facts.append(id);
    if(f.messages!=null)facts.append(el("span","","Сообщений "+num(f.messages)));
    if(f.tools!=null)facts.append(el("span","","Инструментов "+num(f.tools)));
    if(f.bytes!=null)facts.append(el("span","","Вход "+bytes(f.bytes)));
    if(f.reused!=null&&f.history)facts.append(el("span","","Из истории "+num(f.reused)+" / "+num(f.history)));
    if(f.argument_bytes!=null && f.stage==="generating")facts.append(el("span","","Аргументы "+bytes(f.argument_bytes)));
    detail.append(facts);
    if(f.fallback)detail.append(el("p","lf-note","Запрос изменился перед отправкой. В читалке доступна замена."));
    const u=f.usage;
    if(f.stage!=="completed"||!u||u.in==null||u.out==null){
      if(f.stage==="generating")detail.append(el("p","lf-note","Расход появится после ответа модели."));
      return;
    }
    const total=u.in+(u.cache_read||0);
    const graph=el("div","lf-bar"),legend=el("div","lf-legend");
    graph.setAttribute("aria-hidden","true");
    const measure=(kind:string,name:string,count:number,tail="")=>{
      const beam=el("i","lf-"+kind);beam.style.width=(100*count/(total+u.out!||1))+"%";
      graph.append(beam);
      legend.append(el("span","lf-"+kind,name+" "+num(count)+tail));
    };
    if(u.cache_read!=null)measure("cached","Из кэша",u.cache_read,total?" ("+Math.round(u.cache_read*100/total)+"%)":"");
    measure("fresh",u.cache_read==null?"Вход":"Заново",u.in);
    measure("out","Ответ",u.out);
    legend.append(el("span","lf-unit","токены"));
    detail.append(graph,legend);
  }
  function clear(){
    version++;controller?.abort();window.clearTimeout(timer);window.clearTimeout(timeout);paint();
  }
  async function read(){
    if(!root.isConnected||document.hidden)return;
    const mine=++version;controller=new AbortController();
    timeout=window.setTimeout(()=>controller?.abort(),6000);
    let delay=5000;
    try{
      const frame=await api<Frame>("/api/window/live-frame",controller.signal);
      if(version!==mine)return;
      if(frame.state==="live")delay=2000;
      if(frame.state==="changing")delay=700;
      paint(frame);
    }catch{if(version===mine)paint({state:"unknown"})}
    finally{
      if(version===mine){
        window.clearTimeout(timeout);
        timer=window.setTimeout(()=>void read(),delay);
      }
    }
  }
  document.addEventListener("visibilitychange",()=>{clear();if(!document.hidden)void read()});
  return (host:HTMLElement|null)=>{
    if(root.parentElement===host)return;
    clear();root.remove();
    if(!host)return;
    if(host.id==="side-inner")host.prepend(root);
    else host.querySelector(".now-head")!.after(root);
    void read();
  };
}
