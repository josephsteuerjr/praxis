import { t } from '../../lang/lang';
import { button, el, receipt, toggle } from '../dom';
import { cfg, channelBase } from './api';
import './styles/codex-speech.css';

type Voice = Record<string, unknown>;
type Catalog = { voices: string[]; selected: string | null; model: string; checked: number };
const voiceId = (s: unknown): s is string => typeof s === 'string' && /^[a-z][a-z0-9_-]{0,63}$/.test(s);
const title = (id: string) => id[0].toUpperCase() + id.slice(1);
const scope = () => JSON.stringify([cfg.base, cfg.key, cfg.agent]);

// Recording, voice, video and service permission are independent settings. Never
// promote a demo, a catalog entry or a change of recognition to an account edit.
export function recognitionFields(voice: Voice, enabled: () => boolean, changed: () => void) {
  const box = el('div', 'media-options');
  const label = el('label', 'field');
  const select = el('select', 'field-input');
  select.dataset.recognition = 'true';
  select.append(new Option(t('media.local'), 'whisper'), new Option(t('media.auto'), 'auto'),
    new Option(t('media.all'), 'astra'), new Option(t('voice.codex.input'), 'codex'));
  select.value = String(voice.recognition || 'whisper');
  const warning = el('p', 'field-hint');
  warning.setAttribute('aria-live', 'polite');
  const long = toggle(t('media.long_audio'), voice.long_audio === true, on => { voice.long_audio = on; changed(); });
  const check = () => {
    select.disabled = !enabled();
    const codex = select.value === 'codex';
    long.hidden = codex;
    warning.hidden = !enabled() || select.value === 'whisper';
    warning.textContent = codex ? t('voice.codex.disclosure') : t('media.warning');
  };
  select.onchange = () => { voice.recognition = select.value; check(); changed(); };
  label.append(el('span', 'field-label', t('media.mode')), select);
  box.append(label, warning, long);
  check();
  return { box, check };
}

type RecognitionState = { recognition?: string; enabled?: boolean; ready?: boolean };

/** /api/voice checks the saved local route, not login, audio or the TTS bridge. */
export function codexRecognitionStatus(voice: Voice, refresh: () => void) {
  const active = (v: Voice) => v.recognition === 'codex' && v.enabled === true && v.codex_enabled === true;
  let saved = active(voice);
  let state: RecognitionState | null | undefined;
  const box = el('div', 'media-options');
  const note = el('p', 'field-hint');
  note.setAttribute('role', 'status');
  note.dataset.codexStt = '';
  const retry = button(t('ui.ui.kit.phone.dc7dbeb809'), 'quiet', () => { update(undefined); refresh(); });
  box.append(note, retry);
  function paint() {
    const checked = state?.recognition === 'codex' && state.enabled === true;
    const failed = active(voice) && saved && state !== undefined && (!checked || state?.ready !== true);
    const text = voice.recognition !== 'codex' || !voice.enabled ? ''
      : !voice.codex_enabled ? t('voice.codex.off')
      : !saved ? t('voice.codex.stt_save')
      : state === undefined ? t('ui.app.src.voicecard.61bd6769dc')
      : !checked || typeof state?.ready !== 'boolean' ? t('voice.codex.stt_unknown')
      : state.ready ? t('voice.codex.stt_local') : t('voice.codex.stt_unavailable');
    box.hidden = !text;
    retry.hidden = !failed;
    note.className = failed ? 'receipt err' : 'field-hint';
    if (note.textContent !== text) note.textContent = text;
  }
  function update(value: RecognitionState | null | undefined) { state = value; paint(); }
  paint();
  return { box, paint, update, didSave(value: Voice) { saved = active(value); update(undefined); } };
}

function explain(error: unknown, fallback: string) {
  switch (error instanceof Error ? error.message : '') {
    case 'voice_conflict': case 'voice_unavailable': case 'voice_not_selected': return t('voice.codex.required');
    case 'voice_disabled': case 'voice_not_configured': case 'model_changed': case 'model_not_allowed': return t('voice.codex.route');
    case 'subscription_needs_login': case 'chatgpt_required': return t('voice.codex.login');
    case 'bridge_unavailable': case 'codex_unavailable': return t('voice.codex.setup');
    case 'bridge_busy': return t('voice.codex.busy');
    case 'invalid_text': case 'oversized_audio': return t('voice.codex.shorter');
    case 'transcript_mismatch': return t('voice.codex.mismatch');
    case 'cancelled': return t('voice.codex.cancelled');
    default: return fallback;
  }
}

/** A read-only ChatGPT catalog. Binding edits only the existing settings draft;
 * the normal local/server save validates the current account and config revision. */
export function codexSpeech(voice: Voice, changed: () => void) {
  const origin = scope();
  const activeBinding = (v: Voice) => v.voice === 'codex' && v.speak === true && v.codex_enabled === true ? v.codex_voice : undefined;
  let savedBinding = activeBinding(voice);
  let permitted = voice.codex_enabled === true;
  let catalog: Catalog | undefined, pending: AbortController | undefined, url = '';
  const permission = el('div', 'media-options');
  const allow = toggle(t('voice.codex.allow'), permitted, on => {
    voice.codex_enabled = on;
    if (voice.voice === 'codex') voice.speak = false;
    reset(); changed();
  });
  allow.dataset.codexAllow = '';
  permission.append(allow, el('p', 'field-hint', t('voice.codex.route')));
  const box = el('div', 'media-options codex-speech');
  const account = el('strong'), selected = el('p', 'field-hint');
  const more = el('details'), others = el('p', 'field-hint');
  more.append(el('summary', '', t('voice.codex.others')), others);
  const actions = el('div', 'actions');
  const refresh = button(t('voice.codex.refresh'), 'quiet', () => void request(false));
  const bind = button('', 'quiet', () => {
    if (!catalog?.selected || !usable() || pending) return;
    voice.codex_voice = catalog.selected;
    changed();
    box.dispatchEvent(new Event('input', { bubbles: true }));
    paint();
  });
  refresh.dataset.csRefresh = ''; bind.dataset.csBind = '';
  actions.append(refresh, bind);
  const form = el('div', 'media-options');
  const label = el('label', 'field');
  const text = el('textarea', 'field-input');
  text.rows = 2; text.maxLength = 400; text.spellcheck = false; text.autocomplete = 'off';
  text.defaultValue = t('ui.app.src.voicecard.f297e08df6');
  label.append(el('span', 'field-label', t('ui.app.src.voicecard.7e6a2f61ab')), text);
  const preview = button(t('voice.codex.prepare'), 'quiet', () => void request(true));
  preview.dataset.csPreview = '';
  const audio = el('audio');
  audio.setAttribute('aria-label', t('ui.app.src.voicecard.a79bac2572'));
  audio.controls = true; audio.hidden = true; audio.preload = 'none';
  form.append(label, el('p', 'field-hint', t('voice.codex.privacy')), preview, audio);
  const note = el('p', 'receipt'); note.setAttribute('role', 'status');
  const stop = button(t('ui.app.src.voicecard.069639047d'), 'quiet', () => {
    const waiting = !!pending;
    cancel(); receipt(note, waiting ? t('voice.codex.cancelled') : ''); paint();
  });
  box.append(el('p', 'field-hint', t('voice.codex.setup')), selected, actions, account, more,
    form, note, stop, el('p', 'field-hint', t('voice.codex.instructions')));

  function usable() {
    return box.isConnected && !box.closest('[hidden]') && origin === scope()
      && permitted && voice.codex_enabled === true && voice.voice === 'codex';
  }
  function clearAudio() {
    if (!url) return;
    document.removeEventListener('visibilitychange', hush);
    audio.pause(); audio.removeAttribute('src'); audio.hidden = true;
    URL.revokeObjectURL(url); url = ''; audio.load();
  }
  // Settings pages are cached off-DOM. Cancel in-flight requests and drop
  // samples on removal, tab switch, or a change of agent.
  function hush() { if (document.hidden) audio.pause(); }
  const mediaWatch = new MutationObserver(() => { if (!usable()) reset(); });
  function cancel() { mediaWatch.disconnect(); pending?.abort(); pending = undefined; clearAudio(); }
  function reset() { cancel(); catalog = undefined; receipt(note, ''); paint(); }
  function paint() {
    const active = voice.voice === 'codex';
    box.hidden = !active;
    const id = catalog?.selected;
    const chosen = voiceId(voice.codex_voice) ? voice.codex_voice : '';
    selected.textContent = voice.codex_enabled !== true ? t('voice.codex.off')
      : !permitted ? t('voice.codex.route') : chosen ? t('voice.codex.chosen', {voice: title(chosen)}) : '';
    if ((catalog && chosen !== id) || validate()) selected.textContent += ' ' + t('voice.codex.required');
    account.textContent = !catalog ? '' : id ? t('voice.codex.account', {voice:title(id), model:catalog.model}) : t('voice.codex.unselected');
    others.textContent = catalog?.voices.filter(v => v !== id).map(title).join(', ') || '';
    more.hidden = !others.textContent;
    refresh.disabled = !!pending || !permitted || voice.codex_enabled !== true;
    bind.hidden = !id || chosen === id;
    bind.disabled = !!pending;
    bind.textContent = id ? t('voice.codex.bind', { voice:title(id) }) : '';
    form.hidden = !id;
    text.disabled = !!pending;
    preview.disabled = !!pending || !text.value.trim();
    stop.hidden = !url && !pending;
  }
  async function request(sample: boolean) {
    if (pending || !usable() || (sample && (!catalog?.selected || !text.value.trim()))) return;
    const task = pending = new AbortController();
    clearAudio();
    mediaWatch.observe(document.body, {subtree:true, childList:true, attributes:true, attributeFilter:['hidden']});
    if (!sample) catalog = undefined;
    receipt(note, sample ? t('voice.codex.wait') : t('voice.codex.loading')); paint();
    const current = () => task === pending && usable();
    try {
      const response = await fetch(channelBase() + '/api/speech/codex' + (sample ? '/preview' : ''), {
        method: sample ? 'POST' : 'GET', signal: task.signal, cache: 'no-store', redirect: 'error',
        headers: { ...(cfg.key ? { Authorization:'Bearer ' + cfg.key } : {}), ...(sample ? {'Content-Type':'application/json'} : {}) },
        body: sample ? JSON.stringify({ voice:catalog!.selected, expected_model:catalog!.model, text:text.value,
          request_id:Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2,'0')).join('') }) : undefined,
      });
      const result = await response.json();
      if (!current()) return;
      if (!response.ok || result?.ok !== true) throw Error(result?.error);
      if (!sample) {
        const {voices, selected, model} = result;
        if (!Array.isArray(voices) || !voices.every(voiceId) || (selected !== null && !voices.includes(selected))
            || typeof model !== 'string' || !model) throw Error();
        catalog = { voices, selected, model, checked: Date.now() }; receipt(note, '');
      } else {
        if (result.mime !== 'audio/wav' || typeof result.data !== 'string' || result.data.length > 2_800_000) throw Error();
        const bytes = atob(result.data);
        if (bytes.length <= 44 || !bytes.startsWith('RIFF') || bytes.slice(8,12) !== 'WAVE') throw Error();
        url = URL.createObjectURL(new Blob([Uint8Array.from(bytes, c => c.charCodeAt(0))], {type:'audio/wav'}));
        audio.src = url; audio.hidden = false; receipt(note, t('voice.codex.listen'), 'ok');
        document.addEventListener('visibilitychange', hush);
      }
    } catch (error) {
      if (!current()) return;
      if (error instanceof Error && ['voice_not_selected','voice_unavailable','model_changed','model_not_allowed','voice_conflict'].includes(error.message)) catalog = undefined;
      receipt(note, explain(error, sample ? t('voice.codex.sample_error') : t('voice.codex.catalog_error')), 'err');
    } finally {
      if (task === pending) { pending = undefined; if (!url) mediaWatch.disconnect(); paint(); }
    }
  }
  text.oninput = () => { cancel(); receipt(note, ''); paint(); };
  audio.onerror = () => { if (url) { cancel(); receipt(note, t('voice.codex.play_error'), 'err'); paint(); } };
  function validate() {
    if (voice.voice !== 'codex' || !voice.speak || voice.codex_enabled !== true) return '';
    if (savedBinding && savedBinding === voice.codex_voice) return '';
    return voiceId(voice.codex_voice) && catalog?.selected === voice.codex_voice && Date.now() - catalog.checked < 600_000
      ? '' : t('voice.codex.required');
  }
  paint();
  return { box, permission, reset, paint, validate,
    allowed: () => permitted && voice.codex_enabled === true,
    didSave(saved: Voice) { savedBinding = activeBinding(saved); permitted = saved.codex_enabled === true; reset(); },
  };
}
