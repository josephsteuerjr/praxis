import {mountXTTSService} from './praxis-service';
import {mountVoicePanel} from './praxis-voice';
import {perception} from './phone-perception';
import {fishPanel} from './phone-fish';
import {mountCodexSpeech} from './codex-speech';
import previews from './voice-previews.json';
import './phone-system.css';

export type Request = <T>(path:string,body?:unknown,signal?:AbortSignal)=>Promise<T>;
type Provider='fish'|'xtts';
export type Profile={profile_id:string; reference_id:string; model:string; language?:string; speed?:number};
export type Selection=Partial<Profile>&{provider:Provider|'codex'; voice?:string; revision:string; enabled:boolean};
export type Speech={selection:Selection; saved_fish?:Profile[]; fish:{configured:boolean;authenticated?:boolean;models:string[]}};
export type Choice={profile_id:string}|{voice_id:string;model:string};
export const uid=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');

const paths={
  voice:'M2 10v4m4-8v12m4-15v18m4-14v10m4-12v14m4-9v4',
  input:'M9 5a3 3 0 0 1 6 0v7a3 3 0 0 1-6 0zm-4 6v1a7 7 0 0 0 14 0v-1M12 19v3m-3 0h6',
  images:'M5 3h14q2 0 2 2v14q0 2-2 2H5q-2 0-2-2V5q0-2 2-2zM3 17l5-5 4 4 4-5 5 6M16 7h.1',
  thinking:'M12 2c1 7 3 9 10 10-7 1-9 3-10 10-1-7-3-9-10-10 7-1 9-3 10-10zM4 2v4M2 4h4',
  telegram:'M3 11l18-8-4 18-6-5-3 3v-5l9-7-11 6z',
  service:'M4 3h16q1 0 1 1v5q0 1-1 1H4q-1 0-1-1V4q0-1 1-1zM4 14h16q1 0 1 1v5q0 1-1 1H4q-1 0-1-1v-5q0-1 1-1zM7 6.5h2M7 17.5h2',
};
function section(key:keyof typeof paths,title:string,hint:string,body:string) {
  return `<details class="mm-section" ${key==='voice'?'id="praxis-voice-group"':''} ${key==='telegram'?'hidden':''}>
    <summary><svg aria-hidden="true" viewBox="0 0 24 24"><path d="${paths[key]}"/></svg>
    <span><b>${title}</b><small data-hint="${key}">${hint}</small></span></summary>${body}</details>`;
}
export function systemLayout() {
  return `<div class="system-heading"><h1>Система</h1><button type="button" class="settings-link" data-open-agent-settings>Настройки</button></div>
    <div id="system-details">
      <button type="button" data-activity><span data-system-state>Читаю состояние…</span><span>Сейчас →</span></button>
      <h2>Голос и медиа</h2><div class="mm-group">
        ${section('voice','Голос Праксис','Читаю настройки…','<div data-voices></div>')}
        ${section('input','Речь и видео','Распознавание и звук','<div data-perception class="mm-pad"></div>')}
        ${section('images','Изображения','Генерация и правка','<div data-images></div>')}
      </div>
      <h2>Работа Праксис</h2><div class="mm-group">
        ${section('thinking','Модели и мышление','Роли и запасные модели','<div data-thinking></div>')}
        ${section('telegram','Telegram','Подключение аккаунта','<section class="task-row" data-owner-telegram-row hidden></section>')}
        ${section('service','Сервер и диагностика','Управление, службы и журналы',`
          <section class="task-row" id="praxis-control"></section>
          <div data-containers></div><pre class="mono" id="sys-log" hidden></pre>`)}
      </div><p id="sys-note" role="status"></p>
    </div>`;
}
function demos(root:HTMLElement,signal:AbortSignal){
  const key='praxis.voice.demos.v1';
  const stars=new Set<string>();
  try{for(const n of JSON.parse(localStorage.getItem(key)||'[]'))if(typeof n==='string')stars.add(n)}catch{/* session only */}
  root.innerHTML=`<div class="mm-pad">
    <p class="mm-desc">Русские записи с сайта OpenAI. Набор голосов в аккаунте может отличаться. Звёздочка сохраняет образец в избранном на этом устройстве, не меняя голос Праксис.</p>
    <audio controls preload="none" hidden></audio><p role="status" class="mm-desc"></p>
    <div data-gallery></div></div>`;
  const audio=root.querySelector('audio')!;
  const note=root.querySelector<HTMLElement>('[role=status]')!;
  const gallery=root.querySelector<HTMLElement>('[data-gallery]')!;
  let playing='';
  function draw(){
    const rows=[...previews].sort((a,b)=>Number(stars.has(b.name))-Number(stars.has(a.name)));
    gallery.innerHTML=rows.map(({name})=>`<div class="mm-row mm-track">
      <button type="button" data-demo="${name}" aria-pressed="${playing===name}"><span>${playing===name?'Ⅱ':'▶'}</span>${name}</button>
      <button type="button" data-star="${name}" aria-label="Избранное, ${name}" aria-pressed="${stars.has(name)}">${stars.has(name)?'★':'☆'}</button>
    </div>`).join('');
  }
  draw();
  audio.onended=audio.onpause=()=>{if(audio.paused){playing='';draw()}};
  audio.onplaying=()=>{playing=previews.find(p=>p.url===audio.src)?.name||'';draw()};
  gallery.onclick=ev=>{
    const button=(ev.target as Element).closest('button');
    if(!button)return;
    const {demo,star}=button.dataset;
    if(star){
      if(stars.has(star))stars.delete(star);else stars.add(star);
      try{localStorage.setItem(key,JSON.stringify([...stars]))}catch{note.textContent='Избранное доступно до закрытия страницы.'}
      draw();return;
    }
    const clip=previews.find(p=>p.name===demo);
    if(!clip)return;
    if(playing===demo){audio.pause();return}
    audio.src=clip.url;audio.hidden=false;note.textContent=clip.name;
    void audio.play().catch(()=>{if(!signal.aborted&&audio.src===clip.url)note.textContent='Не удалось открыть демо. Проверьте доступ к OpenAI.'});
  };
  return ()=>{audio.pause();audio.removeAttribute('src');audio.load()};
}

export function mountSpeech(root:HTMLElement,raw:Request){
  const request:Request=async<T>(path:string,body?:unknown,signal?:AbortSignal)=>{
    const data=await raw<T&{ok?:boolean;error?:string}>(path,body,signal);
    if(data?.ok===false)throw new Error(data.error||'unavailable');
    return data;
  };
  const disposeInput=perception(root,request);
  const section=root.querySelector<HTMLDetailsElement>('#praxis-voice-group')!;
  const caption=root.querySelector<HTMLElement>('[data-hint="voice"]')!;
  const panel=root.querySelector<HTMLElement>('[data-voices]')!;
  panel.innerHTML=`<div class="mm-pad">
    <div class="mm-row"><b data-current>Читаю профиль…</b><button type="button" class="chip" data-toggle disabled>Озвучка</button></div>
    <p class="mm-desc">Праксис решает, когда отвечать голосом. Пробы слышны только здесь.</p>
    <p role="status" data-info></p>
    <div class="mm-modes" role="group" aria-label="Каталоги голосов">
      <button type="button" data-engine="codex">ChatGPT</button>
      <button type="button" data-engine="fish">Fish</button>
      <button type="button" data-engine="xtts">Сервер</button>
    </div>
    </div><div data-catalog></div>`;
  const engine=panel.querySelectorAll<HTMLButtonElement>('[data-engine]');
  const catalog=panel.querySelector<HTMLElement>('[data-catalog]')!;
  const power=panel.querySelector<HTMLButtonElement>('[data-toggle]')!;
  const info=panel.querySelector<HTMLElement>('[data-info]')!;
  const current=panel.querySelector<HTMLElement>('[data-current]')!;
  const lifetime=new AbortController();
  let selected='codex', active:Selection|undefined, busy=false,version=0, cleanup:(()=>void)|undefined;
  function paint(){
    const name=active?.provider==='codex'?`ChatGPT · ${active.voice?active.voice[0].toUpperCase()+active.voice.slice(1):'голос не указан'}`:
      active?.provider==='fish'?['Fish',active.model].filter(Boolean).join(' · '):'Сервер';
    caption.textContent=!active?'Профиль недоступен':active.enabled?name:`На паузе · ${name}`;
    current.textContent=active?`${active.enabled?'Выбран':'На паузе'} · ${name}`:'Профиль недоступен';
    power.hidden=active?.provider==='codex'&&selected==='codex';
    power.disabled=busy;
    power.textContent=!active?'Проверить':active.provider!==selected?'К голосу':active.enabled?'Выключить':active.provider==='xtts'?'К голосам':'Включить';
  }
  function syncFromCatalog(e:Event){
    ++version;active=(e as CustomEvent<Selection|null>).detail??undefined;info.textContent='';paint();
  }
  for(const name of ['codex-status','codex-selection'])catalog.addEventListener(name,syncFromCatalog,{signal:lifetime.signal});
  async function load(){
    const id=++version;
    try{
      const data=await request<{selection:Selection}>('/api/speech/codex/selection',undefined,lifetime.signal);
      if(id!==version||lifetime.signal.aborted)return;
      if(!data.selection?.revision||!['codex','xtts','fish'].includes(data.selection.provider))throw Error();
      active=data.selection;
    } catch {if(id!==version||lifetime.signal.aborted)return;active=undefined}
    paint();
  }
  async function choose(provider:Provider,enabled:boolean,choice?:Choice){
    if(busy||!active||lifetime.signal.aborted)return false;
    busy=true;paint();info.textContent='Сохраняю…';
    try{
      const response=await request<Selection>('/api/speech/selection',{
        provider,enabled,...choice,request_id:uid(),expected_revision:active.revision
      },lifetime.signal);
      active=response;
      info.textContent=enabled?'Выбор сохранён.':'Озвучка выключена. Профиль сохранён.';
      return true;
    } catch(e) {
      info.textContent=e instanceof Error&&e.message==='config_changed'?'Голос уже изменён. Проверяю текущий выбор.':'Не удалось подтвердить смену. Проверьте текущий голос.';
      return false;
    } finally {
      await load();busy=false;paint();
      if(!lifetime.signal.aborted&&section.open&&selected!=='xtts')open(selected);
    }
  }
  power.onclick=()=>{
    if(!active){void load();return}
    const s=active;
    if(s.provider!==selected||s.provider==='codex'){open(s.provider);return}
    if(s.provider==='xtts'&&!s.enabled){
      catalog.querySelector('[data-studio]')?.scrollIntoView({block:'start'});
      return;
    }
    void choose(s.provider,!s.enabled);
  };
  function close(){
    cleanup?.();cleanup=undefined;
    catalog.replaceChildren();
  }
  function open(name:string){
    close();selected=name;paint();
    engine.forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.engine===name)));
    if(name==='codex'){
      catalog.innerHTML=`<div class="mm-pad" data-account></div>
        <details class="mm-demos"><summary>Образцы с сайта OpenAI</summary><div data-demos></div></details>`;
      const dispose=mountCodexSpeech(catalog.querySelector<HTMLElement>('[data-account]')!,request);
      const examples=catalog.querySelector<HTMLDetailsElement>('.mm-demos')!;
      const host=catalog.querySelector<HTMLElement>('[data-demos]')!;
      let stop:(()=>void)|undefined;
      examples.ontoggle=()=>{stop?.();host.replaceChildren();stop=examples.open?demos(host,lifetime.signal):undefined};
      cleanup=()=>{examples.ontoggle=null;stop?.();dispose()};
    }
    if(name==='xtts'){
      catalog.innerHTML='<div id="praxis-xtts-service"></div><div data-studio></div>';
      const service=mountXTTSService(catalog.querySelector<HTMLElement>('#praxis-xtts-service')!,request);
      const voices=mountVoicePanel(catalog.querySelector<HTMLElement>('[data-studio]')!,async(enabled)=>{
        if(!active)throw Error('unavailable');
        if(!enabled){if(active.provider==='xtts')await load();return}
        if(!await choose('xtts',true))throw Error('config_changed');
      },request);
      cleanup=()=>{service();voices()};
    }
    if(name==='fish'){
      const host=document.createElement('div');catalog.append(host);
      host.innerHTML='<p class="mm-pad mm-desc">Проверяю доступ к Fish…</p>';
      const controller=new AbortController();
      let stop:(()=>void)|undefined;
      cleanup=()=>{controller.abort();stop?.()};
      void request<Speech>('/api/speech/status',undefined,controller.signal).then(status=>{
        if(controller.signal.aborted)return;
        if(!status.selection?.revision||!status.fish)throw Error();
        ++version;active=status.selection;paint();
        stop=fishPanel(host,request,status,async choice=>{await choose('fish',true,choice)});
      }).catch(()=>{
        if(controller.signal.aborted)return;
        host.innerHTML='<div class="mm-pad">Не удалось получить каталог Fish. <button class="chip" type="button">Обновить</button></div>';
        host.querySelector('button')!.onclick=()=>open('fish');
      });
    }
  }
  engine.forEach(b=>b.onclick=()=>{if(b.dataset.engine!==selected)open(b.dataset.engine!)});
  root.addEventListener('voice-role-change',()=>{
    if(section.open&&selected==='codex')open(selected);
  },{signal:lifetime.signal});
  section.ontoggle=()=>{if(section.open)open(selected);else {close();void load()}};
  void load();
  return ()=>{lifetime.abort();section.ontoggle=null;close();disposeInput()};
}
