import type {Request} from './phone-speech';

type Mode = 'whisper'|'auto'|'astra'|'codex';
type Preferences = {recognition:Mode; video_audio:boolean; video_frames:number; revision:string};
const modes:Record<Mode,[string,string]> = {
  codex:['Codex','Голосовые из всех чатов, включая группы, передаются в OpenAI через реле.'],
  whisper:['На сервере','Все записи распознаются локально на сервере.'],
  auto:['Авто','Astra получает звук только из лички владельца. Остальные записи распознаются на сервере.'],
  astra:['Astra 6.3','Звук из всех чатов, включая группы, передаётся в OpenAI через реле.'],
};
export function perception(root:HTMLElement,request:Request) {
  const panel = root.querySelector<HTMLElement>('[data-perception]')!;
  const caption = root.querySelector<HTMLElement>('[data-hint="input"]')!;
  const aborter = new AbortController();
  panel.innerHTML = `<fieldset disabled>
    <legend>Распознавание голоса</legend>
    <div class="mm-modes">${Object.entries(modes).map(([v,[label]])=>
      `<label><input type="radio" name="recognition" value="${v}"><span>${label}</span></label>`).join('')}</div>
    <div aria-live="polite"><p class="mm-summary" data-explain></p><p class="mm-desc" data-limits></p></div>
    <div class="mm-divider"></div>
    <div class="mm-row"><b>Разбор видео</b><label class="mm-audio"><input type="checkbox" data-sound> Со звуком</label></div>
    <label class="mm-range">Кадров по умолчанию <output></output>
      <input type="range" min="1" max="12" step="1" value="6" aria-label="Количество кадров"></label>
    <p class="mm-desc">Праксис выбирает фрагмент до 10 минут. Astra увидит отдельные кадры. Если отключить звук, аудиодорожка останется на сервере.</p>
    <button class="mm-main" type="button" data-save>Сохранить</button>
    </fieldset><p role="status" class="mm-desc"></p><button class="chip" type="button" data-reload hidden>Прочитать заново</button>`;
  const fieldset=panel.querySelector('fieldset')!, sound=panel.querySelector<HTMLInputElement>('[data-sound]')!;
  const frames=panel.querySelector<HTMLInputElement>('input[type=range]')!;
  const save=panel.querySelector<HTMLButtonElement>('[data-save]')!;
  const retry=panel.querySelector<HTMLButtonElement>('[data-reload]')!;
  const note=panel.querySelector<HTMLElement>('[role=status]')!;
  const radio=()=>panel.querySelector<HTMLInputElement>('input[type=radio]:checked')!.value as Mode;
  let previous:Preferences|undefined;
  function show() {
    if(!previous)return;
    const mode=radio();
    panel.querySelector('[data-explain]')!.textContent=modes[mode][1];
    panel.querySelector('[data-limits]')!.textContent=(mode==='codex'?
      'До 10 минут. Нужна роль voice на Sol 6.2, Astra 6.2 или Astra 6.3 через реле. Если запись длиннее или канал недоступен, расшифровки не будет. ':
      mode==='whisper'?'':'Astra принимает записи до 10 минут. Если запись длиннее или реле недоступно, её обработает сервер. ')+
      'Текст остаётся в истории.';
    panel.querySelector('output')!.value=frames.value;
    save.disabled=radio()===previous.recognition && sound.checked===previous.video_audio && +frames.value===previous.video_frames;
  }
  async function sync(body?:Preferences) {
    fieldset.disabled=true;
    previous=undefined;
    caption.textContent='Проверяю настройки…';
    retry.hidden=true;
    note.textContent=body?'Сохраняю…':'Читаю настройки…';
    try {
      const {settings}=await request<{settings:Preferences}>('/api/speech/perception',body,aborter.signal);
      if(aborter.signal.aborted)return;
      if(!settings.revision || !Object.keys(modes).includes(settings.recognition) ||
        typeof settings.video_audio!=='boolean'|| !Number.isInteger(settings.video_frames)||
        settings.video_frames<1||settings.video_frames>12||
        (body&&(settings.recognition!==body.recognition||settings.video_audio!==body.video_audio||
          settings.video_frames!==body.video_frames)))throw Error();
      previous=settings;
      panel.querySelector<HTMLInputElement>(`input[value="${settings.recognition}"]`)!.checked=true;
      sound.checked=settings.video_audio;
      frames.value=String(settings.video_frames);
      caption.textContent=`${modes[settings.recognition][0]} · видео ${settings.video_audio?'со звуком':'без звука'}`;
      fieldset.hidden=fieldset.disabled=false;
      show();
      note.textContent=body?'Сохранено. Применится к следующим записям.':'';
    } catch (e) {
      if(aborter.signal.aborted)return;
      note.textContent=e instanceof Error && e.message==='revision_conflict'?
        'Настройки изменились на другом устройстве. Проверьте их ещё раз.':'Не удалось проверить настройки. Обновите данные.';
      retry.hidden=false;
      fieldset.hidden=true;
      panel.querySelectorAll<HTMLInputElement>('input[type=radio]').forEach(r=>r.checked=false);
      panel.querySelector('[data-explain]')!.textContent='';
      panel.querySelector('[data-limits]')!.textContent='';
      caption.textContent='Настройки не подтверждены';
    }
  }
  panel.addEventListener('input',()=>{note.textContent='';show()},{signal:aborter.signal});
  save.onclick=()=>{if(previous)void sync({revision:previous.revision, recognition:radio(), video_audio:sound.checked, video_frames:+frames.value})};
  retry.onclick=()=>void sync();
  void sync();
  return ()=>aborter.abort();
}
