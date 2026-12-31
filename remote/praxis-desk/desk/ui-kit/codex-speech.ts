import './codex-speech.css';

// Standalone: Window copies this file and its stylesheet, not the phone shell.
type Request = <T>(path:string,body?:unknown,signal?:AbortSignal)=>Promise<T>;
export type VoiceSelection = {provider:string; revision:string; enabled:boolean; voice?:string};
type Catalog = {model:string; voices:string[]; selected:string|null; selection:VoiceSelection};
const endpoint='/api/speech/codex';
const id=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');
const voiceId=(s:unknown):s is string=>typeof s==='string' && /^[a-z][a-z0-9_-]{0,63}$/.test(s);
const title=(s:string)=>s[0].toUpperCase()+s.slice(1);
function valid(s:VoiceSelection){
  return s && typeof s.enabled==='boolean' && typeof s.revision==='string' && !!s.revision &&
    (s.provider==='fish'||s.provider==='xtts'||(s.provider==='codex'&&voiceId(s.voice)));
}
function explain(e:unknown, fallback:string){
  switch(e instanceof Error?e.message:''){
    case 'config_changed': case 'voice_conflict': return 'Настройки Праксис уже изменились. Нажмите «Обновить» и проверьте выбор.';
    case 'voice_not_selected': case 'voice_unavailable': return 'В ChatGPT изменился голос. Нажмите «Обновить».';
    case 'model_changed': return 'Роль voice изменилась. Нажмите «Обновить» и проверьте модель.';
    case 'model_not_allowed': return 'Проверьте роль voice: нужен OpenAI через реле и модель Sol 6.2, Astra 6.2 или Astra 6.3.';
    case 'subscription_needs_login': case 'chatgpt_required': return 'Войдите в ChatGPT на стороне реле и обновите список.';
    case 'voice_disabled': case 'voice_not_configured': return 'Голосовой канал не настроен. Проверьте подключение к реле.';
    case 'unauthorized': return 'Нет доступа. Проверьте подключение устройства и реле.';
    case 'bridge_busy': return 'Голосовой канал занят. Попробуйте чуть позже.';
    case 'oversized_audio': case 'invalid_text': return 'Попробуйте фразу покороче.';
    case 'transcript_mismatch': return 'Запись не совпала с текстом. Попробуйте другую фразу.';
    default: return fallback;
  }
}

/** Account voice is read-only. Only the server-confirmed selection can be bound.
 * Loading a catalog and preparing a sample never start playback or save anything. */
export function mountCodexSpeech(root:HTMLElement,request:Request):()=>void {
  root.innerHTML=`<div class="codex-speech" role="group" aria-label="Голос ChatGPT">
    <div class="cs-row"><div><span>В аккаунте ChatGPT</span><strong data-cs-name>Проверяю…</strong></div>
      <button type="button" data-cs-refresh>Обновить</button></div>
    <p data-cs-saved></p>
    <div data-cs-form hidden>
      <label>Фраза для пробы<textarea maxlength="400" rows="2" spellcheck="false" autocomplete="off">Привет! Это Праксис. Слышишь, как шумит море?</textarea></label>
      <p>Текст пробы уйдёт в OpenAI через реле и потратит часть лимита. В чат ничего не отправится.</p>
      <button type="button" data-cs-preview>Подготовить пробу</button>
      <audio controls preload="none" hidden aria-label="Проба голоса ChatGPT"></audio>
    </div>
    <p role="status" aria-atomic="true"></p>
    <button type="button" data-cs-bind hidden></button>
    <button type="button" data-cs-pause hidden>Приостановить озвучку</button>
    <p>Чтобы сменить голос, выберите его в настройках того же аккаунта ChatGPT. Затем нажмите здесь «Обновить» и включите новый голос для Праксис. Само приложение настройки аккаунта не меняет.</p>
    <details hidden><summary>Другие голоса</summary><p data-cs-others></p></details>
    <p data-cs-model></p>
  </div>`;
  const get=<T extends HTMLElement=HTMLElement>(s:string)=>root.querySelector<T>(s)!;
  const refresh=get<HTMLButtonElement>('[data-cs-refresh]'), preview=get<HTMLButtonElement>('[data-cs-preview]');
  const bind=get<HTMLButtonElement>('[data-cs-bind]'), pause=get<HTMLButtonElement>('[data-cs-pause]');
  const text=get<HTMLTextAreaElement>('textarea'), audio=get<HTMLAudioElement>('audio');
  const note=get('[role=status]'), name=get('[data-cs-name]'), saved=get('[data-cs-saved]');
  const lifetime=new AbortController(), {signal}=lifetime;
  let catalog:Catalog|undefined, selection:VoiceSelection|undefined, url='', busy=false;
  let remote:AbortController|undefined;
  const say=(message:string,error=false)=>{note.textContent=message;note.classList.toggle('cs-error',error)};
  function clearAudio(){
    if(!url)return;
    audio.pause();audio.removeAttribute('src');audio.load();audio.hidden=true;
    URL.revokeObjectURL(url);url='';
  }
  function lock(value:boolean){
    busy=value;
    refresh.disabled=bind.disabled=pause.disabled=text.disabled=value;
    preview.disabled=value||!text.value.trim();
  }
  function paint(){
    const voice=catalog?.selected, s=selection;
    const previous=s?.provider==='codex'?s.voice:undefined;
    name.textContent=!catalog?'Нет данных':voice?title(voice):'Голос не выбран';
    saved.textContent=previous?`У Праксис: ${title(previous)}${s?.enabled?'':' · на паузе'}.`:
      catalog?'Праксис пока не использует голос ChatGPT.':'';
    if(catalog&&previous&&previous!==voice&&s?.enabled)saved.textContent+=' Пока голоса не совпадают, озвучка недоступна.';
    get('[data-cs-form]').hidden=!voice;
    bind.hidden=!voice||!!(s?.enabled&&previous===voice);
    bind.textContent=voice?`Включить ${title(voice)} для Праксис`:'';
    pause.hidden=!previous||!s?.enabled;
    const others=catalog?.voices.filter(v=>v!==voice).map(title)||[];
    get('details').hidden=!others.length;
    get('[data-cs-others]').textContent=others.join(', ');
    get('[data-cs-model]').textContent=catalog?`Роль voice · ${catalog.model}`:'';
  }
  async function send<T>(suffix:string,body?:unknown,requestSignal=signal){
    const data=await request<T&{ok:boolean;error?:string}>(endpoint+suffix,body,requestSignal);
    if(data?.ok!==true)throw Error(data?.error||'unavailable');
    return data;
  }
  function notify(type:string,detail?:VoiceSelection){
    root.dispatchEvent(new CustomEvent(type,{detail,bubbles:true}));
  }
  // A local pause does not depend on getting a response from the voice service.
  async function readLocal(){
    selection=undefined;
    try{
      const data=await send<{selection:VoiceSelection}>('/selection');
      if(signal.aborted)return;
      if(!valid(data.selection))throw Error();
      selection=data.selection;
    }catch{if(!signal.aborted)say(`${note.textContent} Не удалось проверить профиль Праксис.`,true)}
    if(!signal.aborted)notify('codex-status',selection);
  }
  async function load(){
    if(busy||signal.aborted)return;
    lock(true);clearAudio();say('Проверяю настройки ChatGPT…');
    await readLocal();
    if(signal.aborted)return;
    catalog=undefined;paint();name.textContent='Проверяю…';
    const task=remote=new AbortController();pause.disabled=false;
    try{
      const data=await send<Catalog>('',undefined,task.signal);
      if(task.signal.aborted)return;
      if(!valid(data.selection)||typeof data.model!=='string'||!data.model||!Array.isArray(data.voices)||
         !data.voices.every(voiceId)||(data.selected!==null&&!data.voices.includes(data.selected)))throw Error();
      catalog=data;selection=data.selection;notify('codex-status',selection);
      say(data.voices.length?'':'В аккаунте нет доступных голосов. Проверьте настройки ChatGPT.');
    }catch(e){
      if(task.signal.aborted)return;
      catalog=undefined;say(explain(e,'Не удалось получить голоса. Проверьте связь и нажмите «Обновить».'),true);
    }finally{if(!task.signal.aborted){remote=undefined;paint();lock(false)}}
  }
  async function prepare(){
    const voice=catalog?.selected, model=catalog?.model, phrase=text.value.trim();
    if(!voice||!model||!phrase||busy||signal.aborted)return;
    lock(true);clearAudio();say('Готовлю пробу…');
    const task=remote=new AbortController();pause.disabled=false;
    try{
      const result=await send<{data:string;mime:string}>('/preview',{
        voice,text:phrase,request_id:id(),expected_model:model
      },task.signal);
      if(task.signal.aborted)return;
      if(result.mime!=='audio/wav'||typeof result.data!=='string'||result.data.length>2_800_000)throw Error();
      const bytes=atob(result.data);
      if(bytes.length<=44||!bytes.startsWith('RIFF')||bytes.slice(8,12)!=='WAVE')throw Error();
      url=URL.createObjectURL(new Blob([Uint8Array.from(bytes,c=>c.charCodeAt(0))],{type:result.mime}));
      audio.src=url;audio.hidden=false;
      say('Проба готова. Для прослушивания нажмите «Воспроизвести».');
    }catch(e){
      if(task.signal.aborted)return;
      if(e instanceof Error&&['voice_not_selected','voice_unavailable','model_changed','model_not_allowed'].includes(e.message)){
        catalog=undefined;paint();
      }
      say(explain(e,'Не удалось получить пробу. Проверьте связь. Повторный запрос может потратить ещё часть лимита.'),true);
    }finally{if(!task.signal.aborted){remote=undefined;lock(false)}}
  }
  async function select(enabled:boolean){
    const s=selection;
    const voice=enabled?catalog?.selected:s?.provider==='codex'&&s.enabled?s.voice:null;
    if(!s||!voice||signal.aborted||(busy&&(enabled||!remote)))return;
    remote?.abort();remote=undefined;
    lock(true);clearAudio();say('Сохраняю выбор…');
    try{
      const {selection:confirmed}=await send<{selection:VoiceSelection}>('/select',{
        request_id:id(),voice,enabled,expected_revision:s.revision,...(enabled?{expected_model:catalog?.model}:{})
      });
      if(signal.aborted)return;
      if(!valid(confirmed)||confirmed.provider!=='codex'||confirmed.voice!==voice||confirmed.enabled!==enabled)throw Error();
      selection=confirmed;notify('codex-selection',selection);
      say(enabled?`Для Праксис включён голос ${title(voice)}.`:'Озвучка на паузе. Голос сохранён.');
    }catch(e){
      if(signal.aborted)return;
      catalog=selection=undefined;notify('codex-status');paint();
      say(explain(e,'Не удалось подтвердить выбор. Нажмите «Обновить», чтобы проверить текущий голос.'),true);
      await readLocal();
    }finally{if(!signal.aborted){paint();lock(false)}}
  }
  refresh.onclick=()=>void load();
  text.oninput=()=>{clearAudio();say('');preview.disabled=busy||!text.value.trim()};
  audio.onerror=()=>{if(url){clearAudio();say('Не удалось воспроизвести запись на этом устройстве.',true)}};
  preview.onclick=()=>void prepare();bind.onclick=()=>void select(true);pause.onclick=()=>void select(false);
  document.addEventListener('visibilitychange',()=>{if(document.hidden)audio.pause()},{signal});
  void load();
  return ()=>{lifetime.abort();remote?.abort();clearAudio();root.replaceChildren()};
}
