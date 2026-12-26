import { locale, t as uiText } from "../../lang/lang";

export interface UpdateProgress {
  id?: string;
  stage: string;
  job_state?: string;
  label?: string;
  error?: string;
  error_code?: string;
  http_status?: number;
  bytes?: number;
  total_bytes?: number | null;
  can_cancel?: boolean;
  can_resume?: boolean;
  can_reset?: boolean;
  cancel_requested?: boolean;
}

/** New owners advertise permitted actions for the exact job. Keep review
 * cancellation for older receipts, never infer restartability from a label. */
export function updateOperationControls(stage: string, row?: UpdateProgress) {
  const attention = stage === 'attention';
  const state = row?.job_state || '';
  const inactive = ['awaiting','declined','completed','cancelled','superseded'];
  const active = !inactive.includes(state) && (['confirmed','running','paused','attention'].includes(state)
    || !(inactive.includes(stage) || stage === 'failed' || stage === 'needs_resolution'));
  const cancellable = row?.can_cancel ?? (attention || ['waiting_review','waiting_agent'].includes(stage));
  return {
    active,
    cancellable: active && !row?.cancel_requested && !row?.can_reset && cancellable,
    cancelLabel: stage === 'downloading' ? uiText('update.download.cancel')
      : attention ? uiText('ui.ui.kit.window.update.operation.controls.1c45a130c3')
      : uiText('ui.ui.kit.window.update.operation.controls.326245a16e'),
  };
}

// The desktop bridge serializes urllib exceptions with their original text.
// An update feed's 403 is not evidence about the key for the agent channel.
function accessDenied(raw: string, status?: number): string {
  const code = status ?? Number(/\bHTTP(?: Error)?\s+(401|403)\b/i.exec(raw)?.[1]);
  return code === 401 || code === 403 ? uiText('update.http.denied', {status:code}) : '';
}

export function updateFailure(error: unknown, checking = false) {
  const raw = (error instanceof Error ? error.message : String(error ?? '')).trim();
  const denied = accessDenied(raw);
  const reason = raw || uiText('ui.ui.kit.text.b705d031e4');
  return {text: denied || (checking ? uiText('update.check.failed', {reason}) : reason), detail: denied ? raw : ''};
}

/** Report the last counters, not an assertion about bytes still on disk. */
export function updateProgressMessage(row: UpdateProgress) {
  const active = updateOperationControls(row.stage, row).active;
  const download = row.stage === 'downloading' || row.can_reset || row.can_resume || row.error_code === 'download_interrupted';
  let label = row.label || row.stage;
  if ((row.job_state || row.stage) === 'declined') label = uiText('update.proposal.declined');
  else if ((row.job_state || row.stage) === 'awaiting') label = uiText('update.proposal.awaiting');
  else if (active && row.cancel_requested) label = uiText('update.action.cancelling');
  else if (download && row.stage === 'cancelled') label = uiText('update.download.cancelled');
  else if (download && row.stage === 'attention') label = uiText('update.download.interrupted');
  else if (row.stage === 'downloading') label = uiText('update.download.running');
  const parts = [label];
  const {bytes, total_bytes: total} = row;
  if (download && typeof bytes === 'number' && bytes > 0 && Number.isFinite(bytes)) {
    const mib = (n:number) => uiText('ui.ui.kit.window.views.settings.frame.5fcdadeb1a',
      {p0: (n / 1048576).toLocaleString(locale(), {maximumFractionDigits: 1})});
    parts.push(total && Number.isFinite(total) && total >= bytes
      ? uiText('update.download.progress', {amount:mib(bytes), total:mib(total), percent:Math.floor(bytes * 100 / total)})
      : uiText('update.download.transferred', {amount:mib(bytes)}));
  }
  const raw = row.error || '';
  const denied = accessDenied(raw, row.http_status);
  if (denied) parts.push(denied);
  else if (!download && raw) parts.push(raw);
  return {text: parts.join(download && row.stage !== 'downloading' ? ' ' : ' · '), detail: download || denied ? raw : ''};
}
