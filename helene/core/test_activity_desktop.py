"""Synthetic profiles: Window-archive witnesses are neither Telegram nor an ACK cache."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import activity_ram
import work_store


ROOM = 'window-014abcde'
SOURCE = dict(run_id='chat', kind='chat_turn', scope='owner', principal_id='unknown', chat_id=ROOM,
              message_ids=[], owner_stamp='f' * 64, ingress_id='note:20261226T101102000003Z__to__' + ROOM)
TEXT = '  Été\nПроверено 🐍 / 测试 (id 666)  '
MARKER = [1, 2, 0, 3, 4]


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def digest(value, *, ascii=False):
    return sha(json.dumps(value, ensure_ascii=ascii, sort_keys=True, separators=(',', ':')))


def receipt(key):
    return dict(delivery_key=key, message_id='helene-' + sha(key)[:24], chat_id=ROOM)


def message(key, text=TEXT):
    return dict(delivery_key=key, message_id=receipt(key)['message_id'], text=text, outgoing=True,
                timestamp='2026-12-26T14:00:00+00:00', sender_name='Fixture',
                source_audience=dict(chat=ROOM, is_dm=True, owner=True))


def lines(*rows):
    return ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows)


class ActivityDesktop(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir='.')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.memory = self.base / 'memory'
        self.archive = 'groups/' + ROOM + '.jsonl'
        self.choice = dict(goal='Compare', next_move='Check input', slot='☺', report_required=True)
        self.wid = 'case-' + digest([SOURCE['owner_stamp'], ROOM, SOURCE['ingress_id'], '☺'], ascii=True)[:32]
        self.key = 'continuity-report:' + self.wid
        self.history = None
        self.addCleanup(lambda: self.history and self.history.close())

    def write(self, name, data):
        path = self.memory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode('utf-8'))
        return path

    def scan(self, restart=False, *, broken=False):
        if restart and self.history:
            self.history.close()
            self.history = None
        if not self.history:
            self.history = activity_ram.History(self.base)
        list(self.history.walk())
        status = self.history.status()
        self.assertFalse(status['walk_errors'] or status['file_errors'], status)
        self.assertEqual(bool(status['row_errors']), broken, self.history.db.execute(
            'SELECT path,line,issue FROM record WHERE issue IS NOT NULL').fetchall())

    def sql(self, query):
        reply = self.history.ask('sql', query)
        self.assertTrue(reply['ok'], reply)
        return reply['rows']

    def case(self, report, *, notices=None):
        state = report.get('state')
        c = dict(source=dict(SOURCE, call_id='say'), slot='☺', report_required=True, decided_by='return',
                 accept_sha256=digest(['accept', self.choice], ascii=True), report=report,
                 notices=notices or {}, claim={}, wait_for='message')
        card = dict(schema=work_store.SCHEMA, kind='continuity', id=self.wid, revision=10,
                    phase='deliver', run_ids=['return'], continuity=c, goal='Compare',
                    status='done' if state == 'accepted' else 'verifying' if report else 'waiting')
        return self.write('work/tasks/' + self.wid + '/TASK.md', work_store._dump(card, '## Fixture'))

    def test_inventory_flat_legacy_botapi_nested_and_private_desk(self):
        self.write(self.archive, lines(dict(text='input', source_id=SOURCE['ingress_id'], outgoing=False),
                                       dict(text='A' * 24001, system=True, kind='update', outgoing=False)))
        self.write('groups/pult.jsonl', lines(dict(text='old')))
        self.write('groups/-1__topic__4.jsonl', lines(*(dict(text='message', telegram_account=acct,
            source='botapi', source_message_id='6', revision=1, edited=True) for acct in ('a', 'b'))))
        self.write('groups/archive/' + ROOM + '-20261220T113355Z.jsonl', lines(message(self.key)))
        self.write('groups/other/archive.jsonl', lines(dict(kind='message', peer_id='-2', message_id=3)))
        desk = 'case-desk-' + digest(['desk', 'hour', '文'], ascii=True)[:32]
        row = dict(schema='helene.work.desk.v1', id=desk, revision=1, status='ready', updated_at='now',
                   continuity=dict(personal=True, report_required=False, slot='文', source=dict(run_id='hour'),
                                   wait_for='ready', when=0, claim={}, decided_by='hour', desk=dict(label='my note', places=[])))
        self.write('.desk/' + desk + '/card.json', json.dumps(dict(row, state_sha256=digest(row, ascii=True))))
        self.scan()
        self.assertEqual(self.sql('SELECT count(*) FROM desktop_archive'), [[6]])
        self.assertEqual(self.sql('SELECT length(text) FROM desktop_archive WHERE system=1'), [[24001]])
        self.assertEqual(self.sql('SELECT count(*) FROM telegram_archive'), [[1]])
        self.assertEqual(self.sql('SELECT count(DISTINCT telegram_account) FROM desktop_archive'), [[2]])
        self.assertEqual(self.sql('SELECT label,source_run FROM private_desk'), [['my note','hour']])
        self.assertEqual(self.sql('SELECT * FROM window_delivery'), [])

    def test_restart_unknown_attempt_and_same_text_notice_then_final(self):
        note = self.key + ':notice:2'
        self.case(dict(state='unknown', text=TEXT, delivery_key=note, archive_before=MARKER, notice_revision=2))
        self.write(self.archive, '')
        self.scan()
        sql = 'SELECT interim,card_state,state,message_id FROM window_report_receipt ORDER BY interim DESC'
        self.assertEqual(self.sql(sql), [[1, 'unknown', 'unknown', None]])
        path = self.write(self.archive, lines(message(note)))
        self.scan(restart=True)
        self.assertEqual(self.sql(sql), [[1, 'unknown', 'accepted', receipt(note)['message_id']]])
        prior = {note: dict(state='accepted', text=TEXT, delivery_key=note, notice_revision=2, receipt=receipt(note))}
        self.case(dict(state='ready', text=TEXT), notices=prior)
        with path.open('ab') as stream:
            stream.write(lines(message(self.key)).encode())
        self.scan()
        self.assertEqual(self.sql(sql)[1], [0, 'ready', 'unknown', None])  # orphan, no attempt
        self.case(dict(state='accepted', text=TEXT, delivery_key=self.key, receipt=receipt(self.key)), notices=prior)
        self.scan(restart=True)
        self.assertEqual(self.sql(sql), [[1,'accepted','accepted',receipt(note)['message_id']],
                                         [0,'accepted','accepted',receipt(self.key)['message_id']]])
        self.assertEqual(self.sql('SELECT count(*) FROM report_receipt'), [[0]])
        self.assertEqual(self.sql('SELECT source_call,ingress_id FROM window_commitment'), [['say',SOURCE['ingress_id']]])
        self.assertIn('Fixture', self.sql('SELECT original(record_id) FROM task')[0][0])
        path.unlink()
        self.assertFalse(self.history.ask('sql', "SELECT count(*) FROM window_report_receipt WHERE state='accepted'")['ok'])
        self.scan()
        self.assertEqual(self.sql(sql), [[1,'accepted','unknown',None], [0,'accepted','unknown',None]])

    def test_withdrawn_and_suppressed_notices_never_claim_receipts(self):
        old = {}
        for rev, state in enumerate(('not_sent', 'withdrawn'), 1):
            old[self.key + ':notice:' + str(rev)] = dict(state=state, notice_revision=rev, text=TEXT)
        self.case({}, notices=old)
        self.write(self.archive, lines(*(message(key) for key in old)))
        self.scan()
        self.assertEqual(self.sql('SELECT card_state,state FROM window_report_receipt ORDER BY revision'),
                         [['not_sent','unknown'], ['withdrawn','unknown']])

    def test_no_false_ack_on_conflict_or_torn_journal(self):
        self.case(dict(state='accepted', text=TEXT, delivery_key=self.key, receipt=receipt(self.key)))
        good = message(self.key)
        bad = [dict(good, **change) for change in (
            dict(system=True), dict(outgoing=1), dict(media_path='image.jpg'), dict(text=TEXT.strip()),
            dict(message_id='different'), dict(timestamp='2026-02-02'),
            dict(source_audience=dict(chat=ROOM, owner=True, is_dm=1)),
            dict(source_audience=dict(chat='window', owner=True, is_dm=True)))]
        for data, broken in ([(lines(row), False) for row in bad] + [
                (lines(good, dict(good, message_id='other')), False),
                (lines(good, dict(good, delivery_key='other')), False),
                (lines(good) + '{"text":1,"text":2}\n', True), (lines(good) + '{}', True)]):
            self.write(self.archive, data)
            self.scan(restart=True, broken=broken)
            self.assertEqual(self.sql('SELECT card_state,state FROM window_report_receipt'), [['accepted','unknown']])

    def test_reply_requires_matching_guarded_intent_body_archive_and_outcome(self):
        self.case({})
        key = 'telegram-outbox:chat:tool:say'
        guarded = 'X' * 3000 + TEXT
        self.write(self.archive, lines(message(key, guarded)))
        folder = 'runs/2026-12/chat/'
        self.write(folder + 'manifest.json', json.dumps(dict(context=dict(run_id='chat',kind='chat_turn'),
                                                           status='done',event_seq=3)))
        body = json.dumps(dict(key=key, source=SOURCE, room=ROOM, text=guarded,
                               work_id=self.wid, archive_before=MARKER), ensure_ascii=False)
        ref = dict(schema='praxis.result-ref.v1', run_id='chat', result_id='result-0001',
                   path='results/0001-window-work-reply.log', size=len(body.encode()), sha256=sha(body))
        self.write(folder + ref['path'], body)
        call = dict(run_id='chat', call_id='say')
        start = dict(call, seq=1, kind='tool_started', tool='reply', side_effect=True, idempotent=True,
                     idempotency_key=key, args=dict(text='before guard', commitment=dict(self.choice, when=None)))
        intent = dict(call, seq=2, kind='window_reply_intent', name='window-work-reply', result=ref)
        result = dict(call, seq=3, kind='tool_result', name='reply', metadata=dict(outcome='ok'))
        sql = 'SELECT task_id,state FROM window_reply_receipt'
        for outcome, expected in [('in_doubt','unknown'),('ok','accepted')]:
            result['metadata']['outcome'] = outcome
            self.write(folder + 'events.jsonl', lines(start, intent, result))
            self.scan(restart=True)
            self.assertEqual(self.sql(sql), [[self.wid,expected]])
        self.write(folder + 'events.jsonl', lines(start, intent, result, dict(result, seq=4)))
        self.scan(restart=True)
        self.assertEqual(self.sql(sql), [[self.wid,'unknown']])
        self.write(folder + 'events.jsonl', lines(start, intent, result))
        self.write(folder + ref['path'], body + ' ')
        self.scan(restart=True)
        self.assertEqual(self.sql(sql), [[self.wid,'unknown']])

    def test_linked_blocker_resets_debt_and_same_text_final_has_own_key(self):
        root = 'code-1234abcd'
        def origin(cid):
            return dict(tool='coding_session', run_id='chat', call_id=cid, call_key=digest(['chat',cid]))
        promise = dict(schema='helene.linked-report.v1', source=SOURCE, call_key=origin('open')['call_key'])
        owed = dict(promise=promise, decision_revision=None, delivery=dict(state='owed'))
        history, calls = [], {}
        def log(action, **kw):
            history.append(dict(action=action, revision=len(history)+1, at='now', **kw))
        log('accept', origin=origin('open'), report_snapshot=owed)
        card = dict(schema='praxis.work.linked.pilot.v2', root_id=root, id='linked-' + root, history=history,
                    source_run='chat', start_seal='d'*64, reporting_choice=True, calls=calls,
                    address=dict(channel='window', scope='owner', chat=ROOM, delivery_chat=ROOM, messages=[], reply_to=None))
        def save():
            card['revision'] = len(history)
            self.write('work/linked/' + root + '/TASK.md', work_store._dump(dict(card,state_sha256=digest(card)), ''))
        messages = []
        for action in ('block','finish'):
            rev = len(history)+1
            key = 'forge-report:' + digest([root, card['start_seal'], promise, rev, TEXT])
            draft = dict(promise=promise, decision_revision=rev, text=TEXT, delivery=dict(state='ready'))
            who = origin(action)
            calls[who['call_key']] = dict(origin=who, receipt=dict(report_key=key, id=card['id'],
                                                                 root_id=root, action=action, revision=rev))
            log(action, origin=who, report_key=key, report_snapshot=draft, report_required=True)
            log('report', report_snapshot=dict(draft, delivery=dict(state='unknown', archive_before=MARKER)))
            card['report'] = owed if action == 'block' else dict(draft, delivery=dict(state='accepted', receipt=receipt(key)))
            log('report', report_receipt=receipt(key), decision_revision=rev, report_snapshot=card['report'])
            save()
            messages.append(message(key))
            self.write(self.archive, lines(*messages))
            self.scan(restart=True)
            rows = self.sql('SELECT interim,state,message_id FROM window_report_receipt ORDER BY revision')
            self.assertEqual(rows, [[int(i == 0),'accepted',msg['message_id']] for i,msg in enumerate(messages)])
            if action == 'block':
                self.assertEqual(self.sql('SELECT report_state FROM task'), [['owed']])
                log('resume', origin=origin('resume'))
        original = deepcopy(history[3])
        for change in (dict(decision_revision=6), dict(report_receipt=receipt('wrong'))):
            history[3] = dict(original, **change)
            save()
            self.scan(restart=True, broken=True)
            self.assertFalse(self.sql('SELECT * FROM window_report_receipt'))
