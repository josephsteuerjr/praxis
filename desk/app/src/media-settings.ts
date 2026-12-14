import {t} from '../../lang/lang';
import {button, toggle} from '../../ui-kit/dom';
import {el} from '../../ui-kit/window/lib';
import demos from './voice-previews.json';

type Voice = Record<string, unknown>;
export function perception(voice: Voice, enabled: () => boolean) {
  const box=el('div','media-options');
  const label=el('label','field');
  label.append(el('span','field-label',t('media.mode')));
  const select=document.createElement('select');
  select.className='field-input'; select.dataset.recognition='true';
  select.append(new Option(t('media.local'),'whisper'),new Option(t('media.auto'),'auto'),new Option(t('media.all'),'astra'));
  select.value=voice.recognition==='auto'||voice.recognition==='astra'?voice.recognition:'whisper';
  const warning=el('p','field-hint',t('media.warning'));
  const check=()=>{select.disabled=!enabled();warning.hidden=!enabled()||select.value==='whisper'};
  select.onchange=()=>{voice.recognition=select.value;check()};
  label.append(select);
  box.append(label,warning,toggle(t('media.long_audio'),voice.long_audio===true,v=>{voice.long_audio=v}));
  check();
  const clip=el('div','media-options');
  const frames=document.createElement('select'); frames.className='field-input';frames.dataset.frames='true';
  for(let i=1;i<=12;i++)frames.append(new Option(String(i),String(i)));
  frames.value=String(voice.video_frames??6);frames.onchange=()=>{voice.video_frames=Number(frames.value)};
  const count=el('label','field');
  count.append(el('span','field-label',t('media.frames')),frames);
  clip.append(el('strong','field-label',t('media.video')),count,
    toggle(t('media.audio'),voice.video_audio!==false,v=>{voice.video_audio=v}));
  return {box,clip,check};
}

// Store only named synthesis fields. Never include a key, recording, transcript or
// the independent recognition settings. Selecting a favorite edits the draft only.
const names=['voice','tts_speaker','tts_reference','tts_language','tts_device','tts_speed',
  'speed','fish_model','fish_voice','fish_delivery','fish_speed','fish_language'];
function profile(voice: Voice) {
  return Object.fromEntries(names.filter(k=>typeof voice[k]==='string'||typeof voice[k]==='number').map(k=>[k,voice[k]]));
}
function load(key:string):Voice[] {
  try {
    const values=JSON.parse(localStorage.getItem(key)||'[]');
    return Array.isArray(values)?values.filter(v=>v&&['fish','xtts'].includes(v.voice)).map(profile):[];
  } catch{return []}
}
export function voices(voice:Voice, identity:string, apply:()=>void) {
  const original=profile(voice);
  const key='helene.voices.v1:'+identity;
  let saved=load(key);
  const row=el('div','media-options');
  const list=document.createElement('select');list.className='field-input';list.dataset.favorites='true';
  const render=()=>{
    list.replaceChildren(new Option(t('media.saved'),''));
    saved.forEach((v,i)=>list.append(new Option(v.voice==='fish'
      ?'Fish · '+String(v.fish_model)+' · '+String(v.fish_voice)
      :'XTTS · '+String(v.tts_reference||v.tts_speaker||'Ana Florence')+' · '+String(v.tts_language||'ru'),String(i))));
    list.hidden=!saved.length;
  };
  const restore=(p:Voice)=>{
    for(const k of names)delete voice[k];
    Object.assign(voice,p);apply();list.value='';
  };
  list.onchange=()=>{if(list.value!=='')restore(saved[Number(list.value)])};
  const star=button(t('media.fav'),'quiet',()=>{
    const choice=profile(voice);
    const exists=saved.some(x=>JSON.stringify(x)===JSON.stringify(choice));
    saved=saved.filter(x=>JSON.stringify(x)!==JSON.stringify(choice));
    if(!exists)saved.unshift(choice);
    saved=saved.slice(0,32);
    localStorage.setItem(key,JSON.stringify(saved));render();update();
  });
  const update=()=>{star.textContent=(saved.some(x=>JSON.stringify(x)===JSON.stringify(profile(voice)))?'★ ':'☆ ')+t('media.fav')};
  const actions=el('div','actions');
  actions.append(star,button(t('media.reset'),'quiet',()=>{restore(original);update()}));
  row.append(list,actions,el('small','field-hint',t('media.apply')));
  render();update();return {row,update};
}

export function previewGallery() {
  const box=document.createElement('details');box.className='media-options';
  const head=document.createElement('summary');head.textContent=t('media.demo');
  const key='helene.demo-stars.v1';
  const favorites=new Set((localStorage.getItem(key)||'').split(',').filter(Boolean));
  const select=document.createElement('select');select.className='field-input';
  select.setAttribute('aria-label',t('media.demo'));
  const audio=document.createElement('audio');audio.preload='none';audio.controls=true;audio.hidden=true;
  const note=el('small','receipt');
  const render=()=>{
    const current=select.value;
    select.replaceChildren(...demos.map(({name})=>new Option((favorites.has(name)?'★ ':'')+name,name)));
    if(current)select.value=current;
  };
  const stop=()=>{audio.pause();audio.removeAttribute('src');audio.hidden=true;note.textContent=''};
  const play=button(t('ui.app.src.voicecard.adc537d82c'),'quiet',async()=>{
    stop();const demo=demos.find(x=>x.name===select.value)!;
    audio.src=demo.url; audio.hidden=false;
    try{await audio.play()}catch{if(select.value===demo.name)note.textContent=t('media.demofail')}
  });
  const star=button('☆','quiet',()=>{
    if(!favorites.delete(select.value))favorites.add(select.value);
    localStorage.setItem(key,Array.from(favorites).join(','));render();sync();
  });
  star.setAttribute('aria-label',t('media.fav'));
  const sync=()=>{star.textContent=favorites.has(select.value)?'★':'☆'};
  select.onchange=()=>{stop();sync()};box.ontoggle=()=>{if(!box.open)stop()};
  const controls=el('div','actions');controls.append(select,star,play);
  render();sync();box.append(head,el('p','field-hint',t('media.demonotice')),controls,audio,note);
  return {box,stop};
}
