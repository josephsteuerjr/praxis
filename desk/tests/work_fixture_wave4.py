"""Synthetic signed linked card and archived line for the read-only window tests."""
import hashlib
import json

from deskd import rooms


def _hash(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(raw.encode()).hexdigest()


def linked_case(tree, config, room, *, goal='Сверить расчёт', text='SENTINEL', notice=False):
    root = 'code-13aa07bd'
    rid = 'run-20261201T120000000000Z-0123abcd'
    note = 'note:20261201T120000000000Z' + ('' if room == 'window' else '__to__' + room)
    src = dict(scope='owner', kind='chat_turn', principal_id='unknown', chat_id=room,
               run_id=rid, owner_stamp=rooms.owner_stamp(config), message_ids=[], ingress_id=note)
    address = dict(scope='owner', channel='window', chat=room, delivery_chat=room, messages=[], reply_to=None)
    start = _hash('fixture-start')
    initial = _hash([rid, 'start'])
    promise = dict(schema='helene.linked-report.v1', source=src, call_key=initial)
    key = 'forge-report:' + _hash([root, start, promise, 2, text])
    decision = _hash([rid, 'decision'])
    draft = dict(promise=promise, decision_revision=2, text=text, delivery=dict(state='ready'))
    report = dict(draft, delivery=dict(state='unknown', archive_before=[1, 2, 3, 4, 5]))
    origin = dict(run_id=rid, call_id='decision', call_key=decision, tool='coding_session')
    history = [dict(action='accept', revision=1, origin=dict(call_key=initial)),
               dict(action='block' if notice else 'drop', revision=2, report_required=True, origin=origin,
                    report_snapshot=draft, report_key=key),
               dict(action='report', revision=3, report_snapshot=report)]
    at = '2026-12-26T15:12:13+00:00'
    row = dict(schema='praxis.work.linked.pilot.v2', id='linked-' + root, root_id=root,
               goal=goal, next_move='Перепроверить расчёт', phase='reporting', revision=3, updated_at=at,
               author_phase='blocked' if notice else 'dropped', start_seal=start, source_run=rid,
               address=address, report=report, reporting_choice=True, waits={}, history=history,
               calls={decision: dict(origin=origin, receipt=dict(report_key=key))})
    row['state_sha256'] = _hash(row)
    path = tree / 'memory/work/linked' / root / 'TASK.md'
    path.parent.mkdir(exist_ok=True, parents=True)
    header = ''.join(k + ': ' + json.dumps(v) + '\n' for k, v in row.items())
    path.write_bytes(('---\n' + header + '---\n').encode())
    entry = dict(timestamp=at, outgoing=True, text=text, delivery_key=key, message_id=rooms.delivery_id(key),
                 source_audience=dict(chat=room, is_dm=True, owner=True))
    return path, (json.dumps(entry, ensure_ascii=False) + '\n').encode()
