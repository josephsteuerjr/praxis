import { t } from '../../lang/lang';
import { choice, el, toggle } from '../../ui-kit/dom';
import { codexSpeech, recognitionFields } from '../../ui-kit/window/codex-speech';

/** Server-owned config. No host paths, local downloads, provider secrets or
 * second writer: send the edited block through the same revisioned agent form. */
export function serverVoiceFields(voice: Record<string, unknown>, edit: (voice: Record<string, unknown>) => void) {
  const box = el('section', 'voice-settings');
  const enabled = () => voice.enabled === true;
  const input = recognitionFields(voice, enabled, changed);
  const codex = codexSpeech(voice, changed);
  const off = el('p', 'field-hint', t('voice.codex.off'));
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
    off.hidden = !(enabled() && voice.recognition === 'codex' && voice.codex_enabled !== true);
    option.setAttribute('aria-disabled', String(!codex.allowed() && voice.voice !== 'codex'));
  }
  function changed() { edit(voice); paint(); }
  box.append(el('h4','',t('ui.app.src.voicecard.24a0d703af')), codex.permission,
    toggle(t('ui.app.src.voicecard.f837894d3e'), enabled(), on => {voice.enabled = on; changed();}), input.box, off,
    speak,
    providers.el, codex.box);
  paint();
  return {el:box, reset:codex.reset, validate:codex.validate,
    didSave(saved: Record<string, unknown>) {codex.didSave(saved);paint();}};
}
