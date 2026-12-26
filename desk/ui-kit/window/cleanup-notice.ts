import { t as uiText } from "../../lang/lang";
/** An update may finish after this window has opened. Keep its leftovers visible. */
export interface CleanupStatus {
  id?: string; messages: string[]; receipt?: string; startup_confirmed?: boolean; old_folder_removed?: boolean|null
}
export function cleanupNotice(host: HTMLElement, check: () => Promise<CleanupStatus>, intervalMs = 30000) {
  let alive = true, pending = false;
  host.className = 'release-notice'; host.hidden = true; host.setAttribute('role', 'status');
  const details = document.createElement('details');
  const title = document.createElement('summary');
  const explanation = document.createElement('p');
  const list = document.createElement('ul');
  const receipt = document.createElement('p');
  details.append(title, explanation, list, receipt); host.append(details);
  let identity = '';
  const refresh = async () => {
    if (!alive || pending || document.hidden) return;
    pending = true;
    try {
      const value = await check();
      if (!alive) return;
      const messages = Array.isArray(value.messages) ? value.messages.filter(x => typeof x === 'string') : [];
      host.hidden = messages.length === 0;
      const next = JSON.stringify([value.id, messages, value.receipt, value.startup_confirmed, value.old_folder_removed]);
      if (next !== identity) {
        title.textContent = value.startup_confirmed === true ? uiText('update.cleanup.confirmed') : uiText('update.cleanup.check');
        explanation.textContent = value.old_folder_removed === false ? uiText('update.cleanup.remains') :
          value.old_folder_removed === true ? uiText('update.cleanup.removed') : uiText('update.cleanup.unknown');
        identity = next; list.replaceChildren();
        for (const message of messages) {
          const row = document.createElement('li'); row.textContent = message; list.append(row);
        }
        receipt.textContent = value.receipt ? uiText("ui.ui.kit.window.cleanup.notice.6f398304da", {p0: String(value.receipt)}) : '';
      }
    } catch { /* An unavailable local bridge never interrupts the running app. */ }
    finally { pending = false; }
  };
  const visible = () => { if (!document.hidden) void refresh(); };
  document.addEventListener('visibilitychange', visible);
  const timer = window.setInterval(visible, intervalMs);
  void refresh();
  return { refresh, dispose: () => { alive = false; window.clearInterval(timer); document.removeEventListener('visibilitychange', visible); host.remove(); } };
}
