"""Small local-case snapshot for the lower-role evidence envelope.

This is neither a scheduler nor a run census. Focused returns only read their
own card. Owner scope without a live window and a verified ingress is not a
conversation; in particular there is no house-wide view during reflection.
"""
from __future__ import annotations

from datetime import datetime
import os

import frame_language
from run_context import RunContext
import work_agenda as agenda
import work_cases
import work_origin
import work_overview as ov
from work_store import is_case_id

_MAX_CHARS = 3200
_MAX_CARDS = 64


def _audience(run, channel):
    if (not isinstance(run, RunContext) or run.forge_task_id or run.work_alarm_id
            or run.hourly_pulse_id or run.origin_message_ids or not channel
            or run.scope != 'owner' or not channel.is_dm or channel.scope != run.scope
            or channel.hide_identity_load or getattr(channel, 'unattended_mail', False)):
        return None
    if (run.kind == 'chat_turn' and not run.work_id and channel.owner
            and run.principal_id == 'unknown' and channel.principal_id in (None, 'unknown')
            and run.origin_chat_id and run.origin_chat_id == run.delivery_chat_id
            == channel.chat_id == channel.room_chat_id):
        return 'window'
    if (run.kind == 'task_window' and is_case_id(run.work_id)
            and run.principal_id == channel.principal_id == 'praxis:self' and not channel.owner
            and run.origin_chat_id is run.delivery_chat_id is channel.chat_id is channel.room_chat_id is None):
        return 'focused'
    return None


def _recent(fs):
    # Atomic card replacement touches its parent directory. This is a sample,
    # never a claim that nothing else is open. Do not open execution logs here.
    found = []
    with os.scandir(fs.safe('work/tasks', directory=True)) as entries:
        for n, entry in enumerate(entries):
            if n >= 2048:
                break
            if is_case_id(entry.name):
                try:
                    found.append((entry.stat(follow_symlinks=False).st_mtime_ns, entry.name))
                except OSError:
                    continue
    return [name for _, name in sorted(found, reverse=True)]


@frame_language.pinned
@work_origin.read_scope()
def render(base, run, channel):
    try:
        scope = _audience(run, channel)
        if not scope or not work_cases.enabled() or not work_cases.available(run):
            return ''
        fs = ov._Files(base)
        fs.remaining = 4 * 1024 * 1024
        ids = [run.work_id] if run.work_id else _recent(fs)
        now = datetime.now(ov.UTC)
        candidates = []
        for wid in ids:
            if len(candidates) >= _MAX_CARDS or fs.remaining <= 0:
                break
            try:
                row = agenda.admitted(fs, run, wid, open_only=True)
                if row is None:
                    continue
                item = agenda._case(row, now)
                at = ov._stamp(item.get('at')) or now
                candidates.append((agenda._ORDER.index(item['group']), -at.timestamp(), wid, item))
            except agenda.INVALID:
                continue
        if not candidates or not work_cases.available(run):
            return ''
        data = dict(label='work_frame', scope=scope, source='memory/work/tasks/{id}/TASK.md',
                    note=frame_language.text('work.agenda.snapshot'), items=[])
        for _, _, _, item in sorted(candidates):
            data['items'].append(item)
            if len(data['items']) > 6 or len(agenda._encode(data)) > _MAX_CHARS - 16:
                data['items'].pop()
                data['more'] = True
        return agenda._encode(data) if data['items'] else ''
    except agenda.INVALID:
        # No placeholder, problem count or foreign root name in the prompt.
        return ''
