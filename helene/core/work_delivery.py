"""One literal, authored window message per case report or interim notice."""
from contextlib import ExitStack

from core.secrets import credential_floor


def validate_text(text: str) -> None:
    if not isinstance(text, str) or not text.strip() or '\0' in text:
        raise ValueError('invalid_report_text')
    try:
        units = len(text.encode('utf-16-le')) // 2
    except UnicodeEncodeError:
        raise ValueError('invalid_report_text') from None
    if units > 3800 or credential_floor(text):
        raise ValueError('invalid_report_text')


def case_key(row):
    c = row['continuity']
    report = c['report']
    if (row['kind'] != 'continuity' or row['status'] != 'verifying' or row['phase'] != 'deliver'
            or c['report_required'] is not True or c['claim'] or 'receipt' in report
            or report['state'] not in ('ready', 'unknown')):
        raise ValueError('invalid_report')
    validate_text(report['text'])
    key = 'continuity-report:' + row['id']
    if 'notice_revision' in report:
        revision = report['notice_revision']
        if type(revision) is not int or not 0 < revision <= row['revision']:
            raise ValueError('invalid_notice_revision')
        key += f':notice:{revision}'
        if key in c.get('notices', {}):
            raise ValueError('notice_already_settled')
    return key


def file_notice(row, key):
    c = row['continuity']
    c.setdefault('notices', {})[key] = c['report']
    c['report'] = {}
    row.update(status='ready' if c['wait_for'] == 'ready' else 'waiting', phase='execute')


def withdraw_notice(row, run_id, reason):
    """Revoke only an unclaimed notice under the case lock, preserving the wait."""
    key = case_key(row)
    report = row['continuity']['report']
    if report['state'] != 'ready' or set(report) != {'state', 'text', 'notice_revision'}:
        raise ValueError('notice_not_withdrawable')
    report.update(state='withdrawn', withdrawn_by=run_id, reason=reason)
    file_notice(row, key)


def check_resets(manager, authors, locks=None):
    """An exact reset may precede the manifest update. Even a damaged marker holds."""
    import step_control
    for rid in sorted(authors):
        marker = manager.base / 'memory/.control/run-cancel' / (manager.path(rid).name + '.json')
        if locks is not None:
            locks.enter_context(step_control.request_lock(marker))
        try:
            marker.lstat()
        except FileNotFoundError:
            continue
        raise ValueError('report_reset_requested')


def admit_author(manager, rid, statuses, *, related=()):
    """Linearize fresh local admission against ledger and reset publication.

    Both products require a *terminal* author here. No wait for the archive,
    registry or life projection under these locks. Recovery never sends.
    """
    directory = manager.path(rid)
    with manager._locked(directory), ExitStack() as locks:
        check_resets(manager, {rid, *related}, locks)
        manifest = manager._manifest_locked(directory)
        if (manifest['context']['run_id'] != rid or manifest.get('control')
                or manifest.get('status') not in statuses):
            raise ValueError('report_author_held')
