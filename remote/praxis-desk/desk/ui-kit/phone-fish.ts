import {esc} from './text';
import {uid,type Choice,type Request,type Speech} from './phone-speech';

type Voice={id:string;model:string;name:string;author?:string;licensed?:boolean;languages?:string[]};
type Item={key:string;title:string;description:string;choice:Choice;active?:boolean;voice?:Voice};
type Job={state:string;id:string;audio_ready:boolean};
const pendingKey='praxis.fish.preview.v1';
const savedKey='praxis.fish.stars.v1';
let pending='';
function remember(id:string){
  pending=id;
  try{if(id)sessionStorage.setItem(pendingKey,id);else sessionStorage.removeItem(pendingKey)}catch{/* in-memory fallback */}
}
export function fishPanel(root:HTMLElement,request:Request,state:Speech,choose:(choice:Choice)=>Promise<void>){
  const aborter=new AbortController(), signal=aborter.signal;
  const {selection:s,fish}=state;
  const connected=fish.configured&&fish.authenticated!==false;
  const stars=new Map<string,Voice>();
  try{
    pending=sessionStorage.getItem(pendingKey)||pending;
    for(const v of JSON.parse(localStorage.getItem(savedKey)||'[]')){
      if(typeof v?.id==='string'&&typeof v.name==='string'&&fish.models.includes(v.model))stars.set(v.id+':'+v.model,v);
    }
  }catch{/* device storage is optional */}
  if(!/^[a-f0-9]{32}$/.test(pending))pending='';
  root.innerHTML=`<div class="mm-pad">
    ${connected?'':'<p class="err">Fish недоступен. Проверьте подключение перед сменой голоса.</p>'}
    <label class="mm-field">Фраза для пробы<textarea maxlength="400" rows="2">Привет. Проверяем, как звучит этот голос.</textarea></label>
    <details class="mm-options"><summary>Интонация</summary><input type="text" data-delivery maxlength="160" placeholder="Например, тихо и с улыбкой"></details>
    <p class="mm-desc">Каждая новая проба расходует баланс Fish. Текст пробы и интонация передаются в Fish.</p>
    <div data-results><audio controls preload="none" hidden></audio><p class="mm-desc" role="status"></p>
      <button class="chip" type="button" data-check hidden>Проверить пробу</button>
      <button class="chip" type="button" data-cancel-fish hidden>Отменить</button>
      <button class="chip" type="button" data-forget hidden>Закрыть пробу</button>
    </div>
    <div data-saved></div>
    <div class="mm-divider"></div>
    <form><b>Каталог Fish</b>
      <label class="mm-field"><input type="search" aria-label="Поиск в Fish" placeholder="Название, ссылка или ID" maxlength="250"></label>
      <div class="mm-row"><select aria-label="Модель" data-model>${fish.models.map(m=>`<option ${s.model===m?'selected':''}>${esc(m)}</option>`).join('')}</select>
      <select aria-label="Язык" data-lang><option value="ru">Русский</option><option value="">Все языки</option><option value="en">English</option></select></div>
      <div class="mm-row"><button type="submit" class="mm-main" ${connected?'':'disabled'}>Найти голоса</button>
      <button type="button" class="chip" data-favs>Избранное</button></div>
    </form>
    <p data-search-note role="status" class="mm-desc"></p>
    <div data-list></div><button type="button" class="chip" data-more hidden>Показать ещё</button>
    </div>`;
  const get=<T extends HTMLElement=HTMLElement>(sel:string)=>root.querySelector<T>(sel)!;
  const notice=get('[data-results] p'), searchNote=get('[data-search-note]');
  const check=get<HTMLButtonElement>('[data-check]'),cancel=get<HTMLButtonElement>('[data-cancel-fish]');
  const forget=get<HTMLButtonElement>('[data-forget]'),more=get<HTMLButtonElement>('[data-more]');
  const audio=get<HTMLAudioElement>('audio');
  const current=s.provider==='fish'?s.profile_id:'';
  const profiles=state.saved_fish||[];
  const saved:Item[]=profiles.map(p=>({
    key:p.profile_id,choice:{profile_id:p.profile_id},active:p.profile_id===current,
    title:p.profile_id===current?'Выбранный голос':'Сохранённый голос',
    description:[p.model,p.language,p.speed?`×${p.speed}`:'',p.reference_id.slice(0,8)].filter(Boolean).join(' · ')
  })).sort((a,b)=>Number(b.active)-Number(a.active));
  let rows:Item[]=[],epoch=0,page=0,searchId=0,busy=false,choosing=false,starOnly=false;
  let filter:{query:string;model:string;language:string};
  function item(v:Voice):Item{
    return {key:v.id+':'+v.model,voice:v,choice:{voice_id:v.id,model:v.model},title:v.name,
      description:[v.model,v.author,...(v.languages||[]),v.licensed?'Лицензирован Fish':''].filter(Boolean).join(' · ')};
  }
  function card(row:Item,n:number){
    const starred=stars.has(row.key);
    return `<div class="mm-card" data-card="${n}">
      <div class="mm-row"><b>${esc(row.title)}</b>${row.voice?`<button type="button" data-fav aria-pressed="${starred}" aria-label="Избранное, ${esc(row.title)}">${starred?'★':'☆'}</button>`:''}</div>
      <small>${esc(row.description)}</small><div class="mm-buttons">
      <button type="button" class="chip" data-listen>▶ Проба Fish</button>
      ${row.active&&s.enabled?'<span class="mm-on">Выбран</span>':'<button type="button" class="chip" data-use>Выбрать и включить</button>'}</div></div>`;
  }
  function update(){
    check.hidden=forget.hidden=!pending||busy;
    cancel.hidden=!pending||!busy;
    root.querySelectorAll<HTMLButtonElement>('[data-listen]').forEach(b=>b.disabled=busy||!!pending||!connected||choosing);
    root.querySelectorAll<HTMLButtonElement>('[data-use]').forEach(b=>b.disabled=busy||!connected||choosing);
  }
  function draw(){
    get('[data-saved]').innerHTML=saved.map(card).join('');
    get('[data-list]').innerHTML=rows.map((r,n)=>card(r,n+saved.length)).join('');
    update();
  }
  function favorites(){
    starOnly=true;searchId++;more.hidden=true;
    rows=[...stars.values()].map(item);draw();
    searchNote.textContent=rows.length?'Избранное на этом устройстве':'Отметьте голос звёздочкой в каталоге.';
  }
  get('[data-favs]').onclick=favorites;
  async function search(next=false){
    const version=++searchId;
    if(!next){
      filter={query:get<HTMLInputElement>('[type=search]').value.trim(),language:get<HTMLSelectElement>('[data-lang]').value,model:get<HTMLSelectElement>('[data-model]').value};
      rows=[];page=0;draw();
    }
    starOnly=false;more.hidden=true;searchNote.textContent='Ищу голоса…';
    try{
      const {query,model}=filter;
      if(/^https?:\/\//i.test(query)||/^[a-f0-9]{32}$/i.test(query)){
        const res=await request<{voice:Voice}>('/api/speech/fish/resolve',{reference:query,model},signal);
        if(version!==searchId||signal.aborted)return;
        rows=[item(res.voice)];
      }else{
        const res=await request<{voices:Voice[];has_more:boolean}>('/api/speech/fish/search',{...filter,page:page+1},signal);
        if(version!==searchId||signal.aborted)return;
        rows.push(...res.voices.map(item));page++;more.hidden=!res.has_more;
      }
      searchNote.textContent=rows.length?`В списке · ${rows.length}`:'Ничего не найдено. Попробуйте другое название.';
      draw();
    }catch{if(version===searchId)searchNote.textContent='Не удалось получить каталог Fish. Проверьте запрос и подключение.'}
  }
  get<HTMLFormElement>('form').onsubmit=e=>{e.preventDefault();void search()};
  more.onclick=()=>void search(true);
  async function listen(row?:Item){
    if(busy||choosing||signal.aborted)return;
    const text=get<HTMLTextAreaElement>('textarea').value.trim();
    if(row&&(!text||pending)){notice.textContent='Введите текст пробы или проверьте предыдущую.';return}
    const id=row?uid():pending;
    if(!id)return;
    const version=++epoch;
    const valid=()=>!signal.aborted&&epoch===version;
    const path='/api/speech/fish/jobs/'+id;
    remember(id);busy=true;update();audio.pause();audio.hidden=true;
    notice.textContent=row?`Готовлю пробу · ${row.title}`:'Проверяю пробу…';
    get('[data-results]').scrollIntoView({block:'nearest'});
    try{
      let job=row?await request<Job>('/api/speech/fish/jobs',{...row.choice,text,delivery:get<HTMLInputElement>('[data-delivery]').value.trim(),request_id:id},signal):
        await request<Job>(path,undefined,signal);
      for(let n=0;n<60&&['queued','running'].includes(job.state)&&valid();n++){
        await new Promise(resolve=>setTimeout(resolve,1100));
        if(!valid())return;
        job=await request<Job>(path,undefined,signal);
      }
      if(!valid())return;
      if(job.state!=='ready'||job.id!==id){
        if(job.state==='failed'||job.state==='cancelled')remember('');
        notice.textContent=pending?'Результат не подтверждён. Новую пробу не запускаю.':'Проба не готова. Проверьте голос и баланс Fish.';
        return;
      }
      const result=await request<{mime:string;data:string}>(path+'/audio',undefined,signal);
      if(!valid())return;
      if(result.mime!=='audio/ogg'||!result.data)throw Error();
      audio.src='data:audio/ogg;base64,'+result.data;
      audio.hidden=false;remember('');notice.textContent='Проба готова. Голос Праксис не менялся.';
      void audio.play().catch(()=>{if(valid())notice.textContent='Нажмите ▶ на проигрывателе.'});
    }catch{if(valid())notice.textContent='Нет подтверждения от Fish. Проверьте эту же пробу без повторной генерации.'}
    finally{if(valid()){busy=false;update()}}
  }
  check.onclick=()=>void listen();
  cancel.onclick=async()=>{
    if(!pending||!busy)return;
    const id=pending;epoch++;cancel.disabled=true;
    try{
      await request('/api/speech/fish/jobs/'+id+'/cancel',{},signal);
      if(!signal.aborted){remember('');notice.textContent='Проба остановлена здесь. Fish мог уже списать оплату.'}
    }catch{notice.textContent='Отмену не удалось подтвердить.'}
    finally{cancel.disabled=false;busy=false;update()}
  };
  forget.onclick=()=>{if(confirm('Fish мог списать оплату. Закрыть пробу без повторной проверки?')){remember('');notice.textContent='';update()}};
  root.onclick=async ev=>{
    const button=(ev.target as Element).closest('button'),card=button?.closest<HTMLElement>('[data-card]');
    if(!button||!card)return;
    const row=[...saved,...rows][Number(card.dataset.card)];
    if(button.hasAttribute('data-fav')&&row.voice){
      if(stars.has(row.key))stars.delete(row.key);else stars.set(row.key,row.voice);
      try{localStorage.setItem(savedKey,JSON.stringify([...stars.values()]))}catch{searchNote.textContent='Избранное только до закрытия страницы.'}
      if(starOnly)favorites();else draw();
    }
    if(button.hasAttribute('data-listen'))void listen(row);
    if(button.hasAttribute('data-use')&&!choosing&&!busy){
      choosing=true;update();
      try{await choose(row.choice)}finally{choosing=false;update()}
    }
  };
  if(pending)notice.textContent='Есть незавершённая проба. Можно проверить её без новой генерации.';
  draw();
  return ()=>{epoch++;aborter.abort();audio.pause();audio.removeAttribute('src');audio.load();root.onclick=null};
}
