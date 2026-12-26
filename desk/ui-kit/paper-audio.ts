import { t as uiText, locale, UiError } from "../lang/lang";
import { esc } from './text';
import type { PaperMedia, MediaClient } from './paper-media';

interface Wave { loadBlob(blob: Blob): Promise<void>; destroy(): void }
interface WaveModule { create(options: {container: HTMLElement; media: HTMLMediaElement; height: number; waveColor: string; progressColor: string; barWidth: number; barGap: number; dragToSeek: boolean; interact: boolean; normalize: boolean}): Wave }
let loader: (() => Promise<WaveModule>) | undefined;
export function setAudioPlayer(load: () => Promise<WaveModule>) { loader = load; }
const activePlayers = new Set<HTMLAudioElement>();
export function pausePaperAudio() { for (const player of activePlayers) player.pause(); }
const clock = (n: number) => { n = Number.isFinite(n) ? Math.max(0, n) : 0; return `${Math.floor(n / 60)}:${String(Math.floor(n % 60)).padStart(2, '0')}`; };
const title = (media: PaperMedia) => /^(?:voice[-_]|audio[-_]|voice$|[a-f0-9]{32}\.)/i.test(media.name) ? uiText("ui.ui.kit.paper.audio.6e70042869") : media.name;

/* 2.8.7: paint() runs on every poll (2.5 s) and every timeupdate for EVERY voice message in
   the feed. Each identical write was still a DOM mutation (text node replaced, attribute
   reset): a style/accessibility update per message per poll. Write only what changed. */
const setText = (node: Element | null, text: string) => { if (node && node.textContent !== text) node.textContent = text; };
const setHidden = (node: HTMLElement | null, hidden: boolean) => { if (node && node.hidden !== hidden) node.hidden = hidden; };
const setAttr = (node: Element | null, name: string, value: string) => { if (node && node.getAttribute(name) !== value) node.setAttribute(name, value); };
const setDisabled = (node: HTMLButtonElement | null, disabled: boolean) => { if (node && node.disabled !== disabled) node.disabled = disabled; };

export function audioHTML(m: PaperMedia, data: string) {
  return uiText("ui.ui.kit.paper.audio.02851ba6b9", {p0: String(data), p1: String(esc(title(m)))});
}

/* 3.1.1: when one voice card is asked about its transcription again. Pure, so the test drives
   it without a window. Every card that had not reached `ready` used to be asked each 2.5 s:
   a missing file or a refused attachment was asked for as long as the chat stayed open, and a
   chat with a handful of such cards sent eight requests a second. */
export const VOICE_POLL_MS = 2500;
export const VOICE_BACKOFF_MAX_MS = 5 * 60 * 1000;
export interface VoiceProbe { status?: string; retryRequested?: boolean; failures?: number; askAt?: number }
/** The channel has said all it will: ready, refused, or failed with no retry requested. */
export function voiceProbeSettled(probe: VoiceProbe | undefined): boolean {
  const status = probe?.status;
  return status === 'ready' || status === 'unavailable' || (status === 'error' && !probe?.retryRequested);
}
export function voiceProbeDue(probe: VoiceProbe | undefined, now: number): boolean {
  return !probe || (!voiceProbeSettled(probe) && now >= (probe.askAt ?? 0));
}
export function voiceProbeAnswered(status: { status: string; retry_requested?: boolean }, now: number): VoiceProbe {
  return { status: status.status, retryRequested: !!status.retry_requested, failures: 0, askAt: now + VOICE_POLL_MS };
}
/** No usable answer. `refused`: the channel said for good that there is nothing to transcribe. */
export function voiceProbeUnanswered(probe: VoiceProbe | undefined, now: number, refused: boolean): VoiceProbe {
  if (refused) return { status: 'unavailable', failures: 0, askAt: 0 };
  const failures = Math.min((probe?.failures ?? 0) + 1, 12), kept = probe && !voiceProbeSettled(probe) ? probe : undefined;
  return { status: kept?.status, retryRequested: kept?.retryRequested, failures,
    askAt: now + Math.min(VOICE_POLL_MS * 2 ** (failures - 1), VOICE_BACKOFF_MAX_MS) };
}
/** A 4xx answer (not 408/429 "ask later") is a refusal; a lost connection or a 5xx is not. */
export function voiceRefusal(error: unknown): boolean {
  const said = error as { status?: unknown; message?: unknown } | null;
  const status = typeof said?.status === 'number' ? said.status : Number(/:\s*(\d{3})\s*$/.exec(String(said?.message ?? ''))?.[1]);
  return status >= 400 && status < 500 && status !== 408 && status !== 429;
}

/** Audio belongs to the mounted conversation, not its scrolling/virtualized row. */
export function mountPaperAudio(root: HTMLElement, client: MediaClient) {
  type Track = {media: PaperMedia; audio: HTMLAudioElement; waveform: HTMLElement; wave?: Wave; waveMedia?: HTMLAudioElement; waveLoading?: Promise<void>; blob?: Blob; url?: string; loading?: Promise<void>; error?: string; listeners: (() => void)[]};
  const tracks = new Map<string, Track>();
  const statuses = new Map<string, Awaited<ReturnType<NonNullable<MediaClient['voice']>>>>();
  const probes = new Map<string, VoiceProbe>();
  const retrying = new Set<string>();
  let polling = false;
  let active: Track | undefined, disposed = false, generation = 0, volume = 1, speed = 1;
  const bar = document.createElement('section'); bar.className = 'paper-audio-bar'; bar.hidden = true; bar.setAttribute('aria-label', uiText("ui.ui.kit.paper.audio.6d9854fd43"));
  bar.innerHTML = uiText("ui.ui.kit.paper.audio.840c2f4232");
  for (const option of bar.querySelectorAll<HTMLOptionElement>('[data-audio-speed] option')) {
    const value = option.value;
    option.value = value;
    option.textContent = Number(value).toLocaleString(locale());
  }
  // Outside the feed's replaceChildren/scroll transform; disposed with the owner.
  const composer=root.querySelector('#composer');
  if(composer?.parentElement) { bar.dataset.docked='true'; composer.before(bar); }
  else document.body.append(bar);
  const nodes = () => Array.from(root.querySelectorAll<HTMLElement>('.paper-audio[data-paper-path]'));
  const media = (node: HTMLElement): PaperMedia => ({path: node.dataset.paperPath!, kind: 'audio', name: node.dataset.paperName!, mime: node.dataset.paperMime, originalPath: node.dataset.paperOriginal});
  const key = (node: HTMLElement) => client.key(media(node));
  function paint() {
    if (disposed) return;
    for (const node of nodes()) {
      const status = statuses.get(key(node));
      const recognition=status?.status==='error'?uiText("ui.ui.kit.paper.audio.ec5aff00b9"):status?.status==='transcribing'?uiText("ui.ui.kit.paper.audio.87cc4f69bb"):status?.status==='unavailable'?uiText("ui.ui.kit.paper.audio.c026e68ee6"):'';
      setText(node.querySelector('[data-audio-status]'), recognition);
      if (status) {
        const label = node.querySelector<HTMLElement>('[data-voice-state]')!, retry = node.querySelector<HTMLButtonElement>('[data-voice-retry]')!;
        setHidden(label, false);
        setText(label, status.status === 'ready' ? uiText("ui.ui.kit.paper.audio.fb7a8ccf64")+status.transcript : status.status === 'error' ? uiText("ui.ui.kit.paper.audio.dbaa576b22")+status.error : status.status === 'transcribing' ? uiText("ui.ui.kit.paper.audio.87cc4f69bb") : status.status === 'unavailable' ? uiText("ui.ui.kit.paper.audio.95d1502bee") : uiText("ui.ui.kit.paper.audio.690dd9bee4"));
        setHidden(retry, status.status !== 'error'); setDisabled(retry, retrying.has(key(node)) || !!status.retry_requested);
        setText(retry, status.retry_requested ? uiText("ui.ui.kit.paper.audio.e13054c023") : uiText("ui.ui.kit.paper.audio.17c3ca65c4"));
      }
      const track = tracks.get(key(node)); if (!track) continue;
      const a = track.audio, toggle = node.querySelector<HTMLButtonElement>('[data-audio-toggle]')!;
      setText(toggle, a.paused ? '▶' : 'Ⅱ'); setAttr(toggle, 'aria-label', a.paused ? uiText("ui.ui.kit.paper.audio.bdd37eb217") : uiText("ui.ui.kit.paper.audio.65530fd463"));
      setText(node.querySelector('[data-audio-time]'), `${clock(a.currentTime)} / ${clock(a.duration)}`);
      setText(node.querySelector('[data-audio-status]'), track.error || (track.loading ? uiText("ui.ui.kit.paper.audio.1679ed8669") : recognition));
      const seek = node.querySelector<HTMLInputElement>('.paper-audio-seek')!, position = String(Number.isFinite(a.duration) && a.duration ? a.currentTime / a.duration * 1000 : 0); if (seek.value !== position) seek.value = position;
      const slot = node.querySelector<HTMLElement>('.paper-wave')!;
      if (track.waveform.parentElement !== slot) slot.replaceChildren(track.waveform);
    }
    const visibleActive = active && nodes().some(node => {
      if(key(node)!==client.key(active!.media))return false;
      const rect=node.getBoundingClientRect();return rect.bottom>0 && rect.top<innerHeight;
    });
    setHidden(bar, !active || active.audio.paused || !!visibleActive || !root.classList.contains('with-panel'));
    // A floating (undocked) bar reserves room at the bottom of the page (paper-files.css).
    document.body.classList.toggle('paper-audio-floating', !bar.hidden && !bar.dataset.docked);
    if (active) {
      const a = active.audio;
      setText(bar.querySelector('[data-audio-title]'), title(active.media));
      setText(bar.querySelector('[data-audio-bar-time]'), `${clock(a.currentTime)} / ${clock(a.duration)}`);
      const b = bar.querySelector<HTMLButtonElement>('[data-audio-bar-play]')!; setText(b, a.paused ? '▶' : 'Ⅱ'); setAttr(b, 'aria-label', a.paused ? uiText("ui.ui.kit.paper.audio.bdd37eb217") : uiText("ui.ui.kit.paper.audio.65530fd463"));
      const queue = nodes(), i = queue.findIndex(n => key(n) === client.key(active!.media));
      setDisabled(bar.querySelector<HTMLButtonElement>('[data-audio-prev]'), i <= 0);
      setDisabled(bar.querySelector<HTMLButtonElement>('[data-audio-next]'), i < 0 || i >= queue.length - 1);
    }
  }
  function clearWave(t: Track) {
    t.wave?.destroy();t.wave=undefined;
    if(t.waveMedia){t.waveMedia.removeAttribute('src');t.waveMedia.load();}
    t.waveMedia=undefined;
  }
  function drop(k: string, t: Track) {
    t.audio.pause(); activePlayers.delete(t.audio);clearWave(t);
    for (const off of t.listeners) off();
    t.audio.removeAttribute('src'); t.audio.load();
    if (t.url) URL.revokeObjectURL(t.url);
    tracks.delete(k);
  }
  function reconcile() {
    if (disposed) return;
    const kept = new Set(nodes().map(key));
    for (const [k,t] of tracks) if (!kept.has(k) && t !== active) drop(k,t);
    paint(); void pollVoice();
  }
  function unanswered(k: string, e: unknown, refused: boolean) {
    statuses.set(k,{status:'unavailable',error:String(e)});
    probes.set(k,voiceProbeUnanswered(probes.get(k),Date.now(),refused));
  }
  function answered(k: string, status: Awaited<ReturnType<NonNullable<MediaClient['voice']>>>) {
    statuses.set(k,status);
    probes.set(k,voiceProbeAnswered(status,Date.now()));
  }
  async function pollVoice() {
    if(disposed || polling || !client.voice || document.hidden) return;
    polling = true;
    try {
      const askedAt=Date.now();
      for(const node of nodes()) {
        const m=media(node), k=key(node);
        if(!(m.path.startsWith('memory/.control/desk_inbox/attachments/') || m.path.startsWith('memory/telegram-media/')) || !voiceProbeDue(probes.get(k),askedAt)) continue;
        try { const status=await client.voice(m); if(!disposed) answered(k,status); }
        catch(e) { if(!disposed) unanswered(k,e,voiceRefusal(e)); }
        if(disposed) break;
      }
      paint();
    } finally { polling=false; }
  }
  function trackForMedia(m: PaperMedia) {
    const k = client.key(m); let t = tracks.get(k);
    if (!t) {
      const audio = new Audio(); audio.preload = 'metadata'; audio.volume = volume; audio.playbackRate = speed;
      t = {media:m, audio, waveform:document.createElement('div'), listeners:[]}; tracks.set(k,t);
      for (const event of ['play','pause','timeupdate','loadedmetadata','ended','error']) {
        const update = () => { if(event === 'play') { for(const other of activePlayers) if(other !== audio) other.pause(); activePlayers.add(audio); } if(event === 'error') t!.error = uiText("ui.ui.kit.paper.audio.35d8494f82"); paint(); };
        audio.addEventListener(event,update); t.listeners.push(() => audio.removeEventListener(event,update));
      }
    }
    return t;
  }
  const trackFor = (node: HTMLElement) => trackForMedia(media(node));
  async function load(t: Track) {
    if (t.blob) return;
    if (t.loading) return t.loading;
    t.error = undefined;
    t.loading = (async () => {
      const blob = await client.bytes(t.media); if (!blob.size) throw new UiError(uiText("ui.ui.kit.paper.audio.3362268c24"));
      if (disposed || tracks.get(client.key(t.media))!==t) return;
      t.blob = blob;
      // Source first: neither a waveform import nor audio decoding gates play.
      t.url = URL.createObjectURL(blob); t.audio.src = t.url;
    })();
    try { await t.loading; } catch(e) {
      t.blob=undefined;
      if(t.url) URL.revokeObjectURL(t.url); t.url=undefined; t.error = uiText("ui.ui.kit.paper.audio.67a73f4a55");
      throw e;
    } finally { t.loading=undefined; paint(); }
  }
  async function waveform(t: Track) {
    if(t.wave || t.waveLoading || !loader)return;
    t.waveLoading=(async()=>{
      await load(t);const module=await loader!();
      if(disposed || !t.blob || tracks.get(client.key(t.media))!==t)return;
      const color=getComputedStyle(root).getPropertyValue('--ink-3').trim() || '#8a8277';
      // A separate, silent media element keeps optional history decoding from
      // changing the source, playback position or state of the live audio.
      t.waveMedia=new Audio();t.waveMedia.muted=true;
      t.wave=module.create({container:t.waveform,media:t.waveMedia,height:32,waveColor:color,progressColor:color,barWidth:2,barGap:2,dragToSeek:false,interact:false,normalize:true});
      await t.wave.loadBlob(t.blob);
    })();
    try {await t.waveLoading;}catch {clearWave(t);}
    finally{t.waveLoading=undefined;}
  }
  async function play(t: Track) {
    const seq = ++generation;
    if (active !== t) { active?.audio.pause(); active = t; }
    for(const a of activePlayers) if(a !== t.audio) a.pause();
    paint();
    try { await load(t); if(disposed || seq !== generation || active !== t) return; await t.audio.play(); }
    catch(e) { if(!disposed && seq === generation) { t.error = e instanceof Error ? e.message : String(e); paint(); } }
  }
  function toggle(t: Track) { if(t.audio.paused) void play(t); else { ++generation; t.audio.pause(); } }
  function onClick(e: Event) {
    const node = (e.target as Element).closest<HTMLElement>('.paper-audio[data-paper-path]');
    if(!node) return;
    if((e.target as Element).closest('[data-audio-details]')){
      const button=node.querySelector<HTMLButtonElement>('[data-audio-details]')!,detail=node.querySelector<HTMLElement>('.paper-audio-detail')!;
      detail.hidden=!detail.hidden;button.setAttribute('aria-expanded',String(!detail.hidden));
      if(!detail.hidden)void waveform(trackFor(node));
      return;
    }
    if((e.target as Element).closest('[data-voice-retry]') && client.voice) {
      const k=key(node); if(retrying.has(k)) return; retrying.add(k); paint();
      // A retry the channel did not take is asked about again later; the card keeps its own answer until then.
      void client.voice(media(node),true).then(status=>{if(!disposed) answered(k,status);},()=>{if(!disposed) unanswered(k,uiText("ui.ui.kit.paper.audio.ed84939867"),false);}).finally(()=>{retrying.delete(k);paint();});
      return;
    }
    if(!(e.target as Element).closest('[data-audio-toggle]')) return;
    e.preventDefault(); toggle(trackFor(node));
  }
  function onSeek(e: Event) {
    const input = e.target as HTMLInputElement; if(!input.matches('.paper-audio-seek')) return;
    const node = input.closest<HTMLElement>('.paper-audio')!, t=trackFor(node);
    if(Number.isFinite(t.audio.duration)) t.audio.currentTime = Number(input.value)/1000*t.audio.duration;
  }
  function onBar(e: Event) {
    const b=(e.target as Element).closest('button'); if(!b || !active) return;
    if(b.hasAttribute('data-audio-close')) { ++generation; active.audio.pause(); active=undefined; reconcile(); return; }
    if(b.hasAttribute('data-audio-bar-play')) { toggle(active); return; }
    const queue=nodes(), i=queue.findIndex(n=>key(n)===client.key(active!.media));
    const next=queue[i+(b.hasAttribute('data-audio-prev')?-1:1)]; if(next) void play(trackFor(next));
  }
  function onSettings(e: Event) {
    const input=e.target as HTMLInputElement;
    if(input.hasAttribute('data-audio-volume')) volume=Number(input.value);
    if(input.hasAttribute('data-audio-speed')) speed=Number(input.value);
    for(const t of tracks.values()) { t.audio.volume=volume; t.audio.playbackRate=speed; }
  }
  const autoplay: PaperMedia[]=[];
  let autoRunning=false, recording=false, autoEpoch=0, scope='';
  let detachAuto=()=>{};
  const cancelAuto=()=>{++autoEpoch;detachAuto();detachAuto=()=>{};autoRunning=false;};
  async function playNext() {
    if(autoRunning||recording||disposed||!autoplay.length)return;
    autoRunning=true;const epoch=autoEpoch;
    const t=trackForMedia(autoplay.shift()!);
    const done=()=>{detach();if(epoch!==autoEpoch)return;autoRunning=false;void playNext();};
    const detach=()=>{t.audio.removeEventListener('ended',done);t.audio.removeEventListener('error',done);};
    detachAuto=detach;
    t.audio.addEventListener('ended',done,{once:true});t.audio.addEventListener('error',done,{once:true});
    await play(t);
    if(disposed||epoch!==autoEpoch)return;
    if(t.audio.paused){detach();autoRunning=false;void playNext();}
  }
  const incoming=(event:Event)=>{autoplay.push((event as CustomEvent<PaperMedia>).detail);void playNext();};
  const hush=()=>{recording=true;++generation;cancelAuto();pausePaperAudio();autoplay.length=0;};
  const quietEnd=()=>{recording=false;void playNext();};
  const roomChanged=(event:Event)=>{
    const next=(event as CustomEvent<{scope?:string}>).detail?.scope;
    if(!next || next===scope)return;
    scope=next;++generation;cancelAuto();autoplay.length=0;active=undefined;
    for(const [k,t] of tracks)drop(k,t);statuses.clear();probes.clear();paint();
  };
  const preferences=(event:Event)=>{if((event as CustomEvent<{autoplay?:boolean}>).detail?.autoplay===false){++generation;cancelAuto();autoplay.length=0;pausePaperAudio();}};
  addEventListener('helene:voice-incoming',incoming);addEventListener('helene:recording',hush);addEventListener('helene:recording-ended',quietEnd);
  addEventListener('frame-room',roomChanged);addEventListener('helene:voice-preferences',preferences);
  root.addEventListener('click',onClick); root.addEventListener('input',onSeek);
  bar.addEventListener('click',onBar); bar.addEventListener('input',onSettings); bar.addEventListener('change',onSettings);
  const containsAudio = (n: Node) => n instanceof Element && (n.matches('.paper-audio') || !!n.querySelector('.paper-audio'));
  const observer=new MutationObserver(records => { if(records.some(r => [...r.addedNodes,...r.removedNodes].some(containsAudio))) reconcile(); }); observer.observe(root,{childList:true,subtree:true});
  const pollTimer=setInterval(()=>void pollVoice(),2500); void pollVoice();
  reconcile();
  return () => { disposed=true; clearInterval(pollTimer); ++generation;cancelAuto(); observer.disconnect();removeEventListener('frame-room',roomChanged);removeEventListener('helene:voice-preferences',preferences);removeEventListener('helene:voice-incoming',incoming);removeEventListener('helene:recording',hush);removeEventListener('helene:recording-ended',quietEnd);root.removeEventListener('click',onClick); root.removeEventListener('input',onSeek); bar.removeEventListener('click',onBar); bar.removeEventListener('input',onSettings); bar.removeEventListener('change',onSettings); for(const [k,t] of tracks) drop(k,t); active=undefined; bar.remove(); document.body.classList.remove('paper-audio-floating'); };
}
