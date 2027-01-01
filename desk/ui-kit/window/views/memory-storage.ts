import { t } from '../../../lang/lang';
import { button, card, el } from '../../dom';
import { paperButton, paperDialog } from '../../paper-dialog';
import { cfg, electron, shell } from '../api';
import { currentId } from '../agents';

type Mode = 'sqlite' | 'files';
interface Status {
  profile?: string;
  ok: boolean;
  available: boolean;
  mode: Mode | 'unknown';
  state: 'idle' | 'running' | 'failed' | 'done';
  stage?: string;
  backup?: string;
  error?: string;
}

function progress(stage?: string) {
  switch (stage) {
    case 'stopping': return t('memory.storage.stopping');
    case 'switching': return t('memory.storage.switching');
    case 'restarting': return t('memory.storage.restarting');
    default: return t('memory.storage.running');
  }
}

function failure(error?: string) {
  switch (error) {
    case 'busy': return t('memory.storage.busy');
    case 'unavailable': return t('memory.storage.unavailable');
    case 'interrupted': return t('memory.storage.interrupted');
    case 'profile': return t('memory.storage.profile');
    case 'mode': return t('memory.storage.mode');
    case 'pending': return t('memory.storage.pending');
    case 'backup': return t('memory.storage.backup_failed');
    case 'verify': return t('memory.storage.verify');
    case 'switch': return t('memory.storage.failed');
    case 'restart': return t('memory.storage.restart_failed');
    default: return t('memory.storage.unconfirmed');
  }
}

// Settings with an unsaved draft is detached and remounted without rendering.
// Resume observation there too, without keeping any old page or timer alive.
window.addEventListener('frame-section', event => {
  if ((event as CustomEvent).detail === 'settings') {
    document.querySelector('[data-settings-dirty] [data-memory-storage]')?.dispatchEvent(new Event('storage-refresh'));
  }
});

/** Life is an operation on the selected agent, never a setting saved with the form. */
export async function memoryStorageCard(agentName: () => string): Promise<HTMLElement | null> {
  const agent_id = currentId();
  if (electron?.shell !== 'python' || electron.presentation === 'miniapp' || cfg.local_agent === false ||
      cfg.control_only || cfg.needs_local_setup || !agent_id) return null;

  const { base, key } = cfg;
  const sameAgent = () => currentId() === agent_id && cfg.base === base && cfg.key === key;
  // The agent's channel goes offline during transfer. Only poll the desktop owner.
  const read = () => shell<Status>('memory_storage_status', { agent_id }).catch(() => null);
  const initial = await read();
  if (!sameAgent() || initial?.error === 'unsupported') return null;

  const mode = el('strong');
  const status = el('div', 'receipt');
  status.setAttribute('role', 'status');
  const backup = el('p', 'field-hint');
  const row = el('div', 'actions');
  const change = button('', 'quiet', confirm);
  change.setAttribute('aria-haspopup', 'dialog');
  const refresh = button(t('update.action.refresh'), 'quiet', check);
  row.append(mode, change, refresh);
  const section = card(t('memory.storage.title'), row, status, backup);
  section.dataset.memoryStorage = '';
  section.addEventListener('storage-refresh', check);

  let timer: ReturnType<typeof setTimeout> | undefined;
  let source: Mode | undefined;
  let profile: string | undefined;
  let expected: Mode | undefined;
  let pending = false;
  const mounted = () => sameAgent() && section.isConnected;

  function show(result: Status | null) {
    clearTimeout(timer);
    pending = false;
    const running = result?.state === 'running';
    const known = result?.mode === 'sqlite' || result?.mode === 'files' ? result.mode : undefined;
    const terminal = result?.state === 'idle' || result?.state === 'done' || result?.state === 'failed';
    // A previous operation's receipt (or an idle owner after a restart) does
    // not prove that our own request finished. Keep the actual reader visible.
    const unconfirmed = expected && !running && result?.state !== 'failed' &&
      (result?.state !== 'done' || known !== expected);
    if (terminal && !unconfirmed) expected = undefined;
    const failed = !result?.ok || result.state === 'failed' || !!result.error || !!unconfirmed;
    profile = result?.profile;
    source = profile && terminal && result.available === true && result.error !== 'unsupported' ? known : undefined;
    row.hidden = running;
    mode.textContent = known ? t('memory.storage.current', { mode: known === 'sqlite' ? 'SQLite' : t('memory.storage.files') })
      : t('memory.storage.unknown');
    change.hidden = !source;
    change.textContent = source === 'sqlite' ? t('memory.storage.to_files') : t('memory.storage.to_sqlite');
    refresh.hidden = !!source && !failed;
    status.classList.toggle('err', !running && (failed || !terminal || !known));
    if (running) status.textContent = progress(result.stage);
    else if (!result && !expected) status.textContent = '';
    else if (failed || !terminal) status.textContent = failure(result?.error);
    else if (!result.available) status.textContent = t('memory.storage.unavailable');
    else status.textContent = result.state === 'done' && known ? t('memory.storage.done') : '';
    status.hidden = !status.textContent;
    backup.textContent = result?.backup && !unconfirmed ? t('memory.storage.backup', { path: result.backup }) : '';
    backup.hidden = !backup.textContent;
    if (running) timer = setTimeout(check, 1000);
  }

  async function check() {
    if (pending || !mounted()) return;
    clearTimeout(timer);
    pending = true;
    refresh.disabled = change.disabled = true;
    const result = await read();
    refresh.disabled = change.disabled = false;
    if (sameAgent()) show(result);
  }

  function confirm() {
    if (!source || pending || !mounted()) return;
    const from = source, target = from === 'sqlite' ? 'files' : 'sqlite';
    const selected = profile;
    const modal = paperDialog(target === 'sqlite' ? t('memory.storage.question_sqlite') : t('memory.storage.question_files'));
    modal.body.append(el('strong', 'storage-agent', t('memory.storage.agent', { agent: agentName() || agent_id, id: agent_id })),
      el('p', '', t('memory.storage.explain')), el('p', 'paper-lead', t('memory.storage.space')));
    const apply = paperButton(t('memory.storage.confirm'), async () => {
      if (!modal.dialog.open || apply.disabled) return;
      apply.disabled = true;
      if (pending || !mounted() || from !== source || selected !== profile) {
        const stale = el('p', 'receipt err', mounted() ? t('memory.storage.mode') : t('memory.storage.profile'));
        stale.setAttribute('role', 'alert');
        modal.body.replaceChildren(stale);
        return;
      }
      modal.dialog.close();
      pending = true;
      expected = target;
      source = undefined;
      change.hidden = refresh.hidden = backup.hidden = true;
      status.hidden = false;
      status.classList.remove('err');
      status.textContent = t('memory.storage.waiting');
      const result = await shell<Status>('memory_storage_switch', { agent_id, profile: selected, from, target, confirmed: true }).catch(() => null);
      // Lost admission is not a rejection. Only a fresh status read is safe.
      if (sameAgent()) show(result);
    }, true);
    modal.footer.append(paperButton(t('ui.ui.kit.window.views.settings.frame.8fbe9b75cb'), () => modal.dialog.close()), apply);
  }

  show(initial);
  return section;
}
