import { t } from '../../lang/lang';
import { choice, el, toggle } from '../../ui-kit/dom';
import { api } from '../../ui-kit/window/api';
import { codexRecognitionStatus, codexSpeech, recognitionFields } from '../../ui-kit/window/codex-speech';

/** Server-owned config. No host paths, local downloads, provider secrets or
 * second writer: send the edited block through the same revisioned agent form. */
export function serverVoiceFields(voice: Record<string, unknown>, edit: (voice: Record<string, unknown>) => void) {
  const box = el('section', 'voice-settings');
  const enabled = () => voice.enabled === true;
  const input = recognitionFields(voice, enabled, changed);
  const codex = codexSpeech(voice, changed);
  let reading = 0;
  const recognition = codexRecognitionStatus(voice, () => void refresh());
  async function refresh() {
    const request = ++reading;
    try {
      const state = await api('/api/voice');
      if (request === reading) recognition.update(state);
    } catch {
      if (request === reading) recognition.update(null);
    }
  }
  const providers = choice([
    {value:'xtts', title:'XTTS'}, {value:'fish', title:'Fish'}, {value:'codex', title:t('voice.codex.title')},
  ], String(voice.voice || 'xtts'), value => { voice.voice = value; codex.reset(); changed(); });
  providers.el.classList.add('voice-providers');
  const option = providers.el.querySelector<HTMLButtonElement>('[data-value="codex"]')!;
  const speak = toggle(t('ui.app.src.voicecard.1551881f7b'), voice.speak === true, on => {
    voice.speak = on; if (!on) codex.reset(); changed();
  });
  function paint() {
    input.check(); codex.paint();
    speak.setAttribute('aria-checked', String(voice.speak === true));
    speak.setAttribute('aria-disabled', String(!voice.speak && voice.voice === 'codex' && !codex.allowed()));
    recognition.paint();
    option.setAttribute('aria-disabled', String(!codex.allowed() && voice.voice !== 'codex'));
  }
  function changed() { edit(voice); paint(); }
  box.append(el('h4','',t('ui.app.src.voicecard.24a0d703af')), codex.permission,
    toggle(t('ui.app.src.voicecard.f837894d3e'), enabled(), on => {voice.enabled = on; changed();}), input.box, recognition.box,
    speak,
    providers.el, codex.box);
  function checkSaved(saved: Record<string, unknown>) {
    recognition.didSave(saved);
    if (saved.enabled === true && saved.recognition === 'codex' && saved.codex_enabled === true) void refresh();
  }
  paint(); checkSaved(voice);
  return {el:box, reset:codex.reset, validate:codex.validate, checkSaved,
    didSave(saved: Record<string, unknown>) {codex.didSave(saved); checkSaved(saved); paint();}};
}
