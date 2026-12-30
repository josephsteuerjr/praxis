"""Synthetic profile only. The real outbox writes journals; no transport is opened."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import activity_work as work
from telegram_outbox import TelegramOutbox
import work_store


OUTBOX = 'memory/.state/telegram_outbox'
TASK = 'memory/work/tasks/case-1/TASK.md'
FORGE = 'memory/.forge/tasks/code-1234abcd'


def digest(row):
    return hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class ActivityWork(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir='.')
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).absolute()
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('''PRAGMA foreign_keys=ON;
            CREATE TABLE record(id INTEGER PRIMARY KEY,path TEXT,line INTEGER,issue TEXT,UNIQUE(path,line));
            ''' + work.SCHEMA)
        self.raw = {}
        self.db.create_function('original', 1, self.raw.__getitem__)
        # This unit tests the journal parser; test_activity_bridge exercises
        # the actual file verification through the complete RAM service.
        self.db.create_function('verify_journal', 1, lambda rid: int(rid in self.raw))

    def add(self, path, value, line=0):
        rid = self.db.execute('INSERT INTO record(path,line) VALUES(?,?)', (path, line)).lastrowid
        self.raw[rid] = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        try:
            work.index(self.db, rid, path, line, value)
        except ValueError:
            self.db.execute("UPDATE record SET issue='malformed' WHERE id=?", (rid,))
            raise
        return rid

    def scan(self):
        for path, fmt in work.files(self.base):
            name = path.relative_to(self.base).as_posix()
            if fmt == 'jsonl':
                for seq, raw in enumerate(path.read_bytes().split(b'\n')[:-1], 1):
                    self.add(name, json.loads(raw), seq)
            elif fmt == 'blob':
                self.add(name, None)
            else:
                value = path.read_text(encoding='utf-8')
                self.add(name, json.loads(value) if fmt == 'json' else value)

    def query(self, sql):
        return self.db.execute(sql).fetchall()

    def case(self, report, **fields):
        source = dict(run_id='chat', call_id='say', kind='chat_turn', scope='known', chat_id='42',
                      principal_id='42', message_ids=[87, 88])
        c = dict(source=source, wait_for='ready', report_required=True, decided_by='return', report=report,
                 reporting_choice=True, next_move='Check', consumed_forge=[['code-1234abcd', 'agent-1']], **fields)
        card = dict(schema=work_store.SCHEMA, kind='continuity', id='case-1', revision=7, phase='deliver',
                    status='done', run_ids=['return'], continuity=c, goal='Сверить\u2028дерево')
        self.add(TASK, work_store._dump(card, '## Original notes'))

    def server_attempt(self, box, key, *, observed=None):
        # Imported service journals can include fields which a local Telegram
        # writer never produces. Add a synthetic row before the stored ACK.
        entry = box.get(key)['id']
        path = box._event_path(entry)
        rows = list(map(json.loads, path.read_bytes().splitlines()))
        if observed:
            rows[0]['data']['intent']['addressed_observed_message_ids'] = observed
        event = box._new_event(entry, 'attempt', {'attempt': 1})
        rows.insert(1, event)
        path.write_bytes(b''.join(json.dumps(r).encode() + b'\n' for r in rows))
        return event['event_id']

    def test_promise_execution_report_and_receipt_loss(self):
        box = TelegramOutbox(self.base / OUTBOX)
        key = 'telegram-outbox:chat:tool:say'
        box.prepare_text(key, peer_id=42, run_id='chat', call_id='say', purpose='tool:reply', text='Проверю')
        box.record_retry(key, 'ACK missing')
        box.mark_accepted(key, message_id=93)
        key = 'continuity-report:case-1'
        box.prepare_text(key, peer_id=42, run_id='schedule:' + key, call_id='report',
                         purpose='tool:continuity_report', text='Готово', reply_to=88)
        ack = box.mark_accepted(key, message_id=94)
        attempt = self.server_attempt(box, key)
        self.case(dict(text='Готово', state='accepted', receipt=ack['receipt'], attempt_event_id=attempt, outbox_key=key))
        self.scan()
        sql = '''SELECT t.task_id,t.chat_id,t.source_run,t.source_call,p.message_id,t.decision_run,t.status,
                        r.card_state,r.state,r.message_id,original(r.record_id)
                 FROM task t JOIN delivery p ON p.run_id=t.source_run AND p.call_id=t.source_call
                    AND p.chat_id=t.chat_id AND p.purpose='tool:reply'
                 JOIN report_receipt r ON r.record_id=t.record_id AND r.interim=0 WHERE t.kind='continuity' '''
        row, = self.query(sql)
        self.assertEqual(row[:-1], ('case-1', '42', 'chat', 'say', 93, 'return', 'done', 'accepted', 'accepted', 94))
        self.assertIn('Original notes', row[-1])
        self.assertEqual(self.query('SELECT message_id FROM task_message ORDER BY ordinal'), [(87,), (88,)])
        self.assertEqual(self.query("SELECT run_id FROM task_run WHERE role='execution'"), [('return',)])
        self.assertEqual(self.query("SELECT unit_id FROM task_worker WHERE relation='consumed'"), [('agent-1',)])
        rid, = self.query('SELECT receipt_record_id FROM report_receipt')[0]
        self.assertEqual(json.loads(self.raw[rid])['data']['message_id'], 94)
        self.db.execute('DELETE FROM record WHERE id=?', (rid,))
        self.assertEqual(self.query(sql)[0][-4:-1], ('accepted', 'unknown', None))
        self.db.execute('DELETE FROM record')
        for (table,) in self.query("SELECT name FROM sqlite_master WHERE type='table'"):
            self.assertEqual(self.query('SELECT * FROM ' + table), [])

    def test_mismatch_and_late_receipt_are_distinct(self):
        box = TelegramOutbox(self.base / OUTBOX)
        key = 'continuity-report:case-1'
        box.prepare_text(key, peer_id=42, run_id='schedule:' + key, call_id='report',
                         purpose='tool:continuity_report', text='A', reply_to=88)
        box.mark_accepted(key, message_id=123)
        attempt = self.server_attempt(box, key)
        self.scan()
        for body, token, expected in [('B', attempt, 'unknown'), ('A', 'other', 'unknown'), ('A', attempt, 'accepted')]:
            self.db.execute('DELETE FROM record WHERE path=?', (TASK,))
            self.case(dict(text=body, state='unknown', attempt_event_id=token, outbox_key=key))
            self.assertEqual(self.query('SELECT card_state,state FROM report_receipt'), [('unknown', expected)])

    def test_telegram_topics_files_broken_journals_and_repair_guard(self):
        box = TelegramOutbox(self.base / OUTBOX)
        f = self.base / 'picture.jpg'
        f.write_bytes(b'synthetic')
        box.prepare_file('photo', peer_id=-5, source=f, visible_filename='photo.jpg', mime='image/jpeg',
                         caption='photo', run_id='r', call_id='a', purpose='tool:send_file', topic_id=7, media_kind='photo')
        box.mark_accepted('photo', message_id=51)
        box.prepare_text('unfinished', peer_id=-5, run_id='r', call_id='b', purpose='tool:reply',
                         text='no ACK', topic_id=8)
        self.server_attempt(box, 'unfinished', observed=[501, 502])
        self.scan()
        self.assertEqual(self.query('SELECT chat_id,media_kind,state,message_id FROM delivery ORDER BY chat_id'),
                         [('-5__topic__7', 'photo', 'accepted', 51), ('-5__topic__8', None, 'in_flight', None)])
        self.assertEqual(self.query('SELECT chat_id,message_id FROM delivery_observed ORDER BY ordinal'),
                         [('-5__topic__8', 501), ('-5__topic__8', 502)])
        rid, eid = self.query("SELECT receipt_record_id,entry_id FROM delivery WHERE outbox_key='photo'")[0]
        receipt = self.raw[rid]
        sql = "SELECT state,message_id FROM delivery WHERE outbox_key='photo'"
        guard = self.add(f'{OUTBOX}/quarantine/.{eid}.jsonl.repair', '{}')
        self.assertEqual(self.query(sql), [('unknown', None)])
        self.db.execute('DELETE FROM record WHERE id=?', (guard,))
        self.assertEqual(self.query(sql), [('accepted', 51)])
        path = f'{OUTBOX}/entries/{eid}.jsonl'
        with self.assertRaises(ValueError):
            self.add(path, json.loads(self.raw[rid]), 3)  # duplicate event id
        self.assertEqual(self.query(sql), [('unknown', None)])
        self.db.execute('DELETE FROM record WHERE path=? AND line>=2', (path,))
        for field in ('peer_id', 'topic_id', 'random_id', 'message_id', 'media_kind', 'sha256'):
            event = json.loads(receipt)
            event['data'][field] = -9 if field.endswith('id') else 'wrong'
            with self.assertRaises(ValueError):
                self.add(path, event, 2)
            self.assertEqual(self.query(sql), [('unknown', None)])
            self.db.execute('DELETE FROM record WHERE path=? AND line=2', (path,))

    def test_file_ack_replay_preserves_proof_shape(self):
        box = TelegramOutbox(self.base / OUTBOX)
        picture = self.base / 'picture.jpg'
        picture.write_bytes(b'synthetic')
        entry = box.prepare_file('photo', peer_id=-5, source=picture, visible_filename='photo.jpg',
            mime='image/jpeg', caption='photo', run_id='r', call_id='a', purpose='tool:send_file',
            topic_id=7, media_kind='photo')['id']
        full = box.mark_accepted('photo', message_id=51)['receipt']
        short = {k: full[k] for k in ('message_id', 'random_id')}
        self.scan()
        path = f'{OUTBOX}/entries/{entry}.jsonl'
        intent = json.loads((self.base / path).read_bytes().splitlines()[0])
        for first, second in ((short, full), (full, short)):
            self.db.execute('DELETE FROM record WHERE path=? AND line>=2', (path,))
            state = box._apply_event(None, intent)
            for seq in (2, 3):
                row = box._new_event(entry, 'accepted', first)
                state = box._apply_event(state, row)
                self.add(path, row, seq)
            self.assertEqual(self.query('SELECT state FROM delivery'), [('accepted',)])
            mismatch = box._new_event(entry, 'accepted', second)
            with self.assertRaises(ValueError):
                box._apply_event(state, mismatch)
            with self.assertRaises(ValueError):
                self.add(path, mismatch, 4)
            self.assertEqual(self.query('SELECT state FROM delivery'), [('unknown',)])

    def test_linked_history_blocker_not_final(self):
        box = TelegramOutbox(self.base / OUTBOX)
        root = 'code-1234abcd'
        address = dict(chat='-5__topic__7', room='-5', topic=7, channel='telegram', delivery_chat='-5__topic__7',
                       messages=[12], reply_to=12, scope='group')
        origin = dict(run_id='run0', call_id='open')
        promise = dict(address=address, required=True)
        first = dict(promise=promise, decision_revision=None, draft=None, delivery=dict(state='owed'))
        history = []
        def log(action, **fields):
            history.append(dict(revision=len(history)+1, action=action, at='2026-10-10', **fields))
        log('accept', origin=origin, report_snapshot=first)
        log('created', run_id='run1')
        body = 'Нужен архив'
        sha = hashlib.sha256(body.encode()).hexdigest()
        key = f'linked-report:{root}:3:{sha}'
        box.prepare_text(key, peer_id=-5, topic_id=7, reply_to=12, run_id='run1', call_id='send',
                         purpose='tool:linked_report', text=body)
        ack = box.mark_accepted(key, message_id=14)
        log('block', blocked_by='sender', origin=dict(run_id='run1'))
        interim = dict(promise=promise, decision_revision=3, interim=True,
                       draft=dict(text=body, sha256=sha, decision_revision=3),
                       delivery=dict(state='accepted', idempotency_key=key, run_id='run1', call_id='send', receipt=ack['receipt']))
        log('report', report_snapshot=interim)
        log('resume', report_snapshot=first, origin=dict(run_id='run2'))
        card = dict(schema='praxis.work.linked.pilot.v2', root_id=root, id='linked-' + root, history=history,
                    revision=len(history), source_run='run0', address=address, report=first, author_phase='active')
        self.add('memory/work/linked/' + root + '/TASK.md', work_store._dump(dict(card, state_sha256=digest(card)), ''))
        self.scan()
        self.assertEqual(self.query('SELECT interim,state,message_id FROM report_receipt ORDER BY interim'),
                         [(0, 'unknown', None), (1, 'accepted', 14)])
        self.assertEqual(self.query('SELECT count(*) FROM task_event'), [(5,)])
        log('failed_before_presentation', claim=dict(run_id='lost'), status='failed')
        review = dict(kind='review', task_id=root, review_id='vote', review_task_id='critic-task',
                      unit_id='first', members=['first','second'])
        card.update(revision=6, results={'summary': dict(fact=review)})
        self.db.execute('DELETE FROM record WHERE path LIKE ?', ('memory/work/linked/%',))
        self.add('memory/work/linked/' + root + '/TASK.md', work_store._dump(dict(card, state_sha256=digest(card)), ''))
        self.assertEqual(self.query('SELECT forge_task_id,review_id FROM task_review'), [(root,'vote')])
        self.assertEqual(self.query('SELECT forge_task_id,unit_id FROM task_worker ORDER BY unit_id'),
                         [('critic-task','first'),('critic-task','second')])
        self.assertEqual(self.query("SELECT run_id FROM task_run WHERE role='execution' ORDER BY ordinal"),
                         [('run1',),('lost',)])

    def test_discovery_schedules_workers_wakes_and_events(self):
        self.assertEqual(list(work.files(self.base)), [])
        path = FORGE + '/agents/agent-1/'
        sources = {
            'memory/tasks.json': [dict(id='old', kind='wake', target='promise:42', status='done'),
                                  dict(id='due', kind='wake', status='focus_pending', work_id='c',
                                       after_forge=['code-1234abcd', 'agent-1'], claim={'run_id': 'r'})],
            'memory/.state/group_wakes.json': {'current': {'-10': {'message_id': 9, 'also_addressed': [{'message_id': 8}]}},
                                               'waiting': {}, 'consumed': {'-10': [7]}},
            'memory/.state/core_events.jsonl': dict(id='e1', ts=123, kind='subagent_result', source='forge',
                                                     payload=dict(task_id='code-1234abcd', agent_id='agent-1')),
            'memory/.state/core_events_delivered.json': {'attempts': {'e1': 3}},
            'memory/.forge/wake_seen.json': ['code-1234abcd:agent-1'],
            'memory/work/tasks/c/events.jsonl': dict(kind='intent', action='accept', revision=1, at='2020'),
            FORGE + '/task.json': dict(id='code-1234abcd', goal='Test', origin_chat='-10', run_context=dict(run_id='rid')),
            FORGE + '/events.jsonl': dict(kind='agent_finished', at='2020', agent_id='agent-1'),
            FORGE + '/reviews/review-a/author-disposition.json': {'decision': 'defer'},
            path + 'request.json': dict(id='agent-1', task_id='code-1234abcd', role='worker'),
            path + 'result.json': dict(status='done'), path + 'payloads/a.txt': 'original',
            path + 'events.jsonl': dict(kind='start', at='2020', seq=1),
        }
        for rel, data in {**sources, 'memory/work/BOARD.md': 'not canonical', 'memory/runs/r/events.jsonl': {}}.items():
            file = self.base / rel
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(json.dumps(data) + '\n', encoding='utf-8')
        self.assertEqual({p.relative_to(self.base).as_posix() for p, _ in work.files(self.base)}, set(sources))
        self.scan()
        self.assertEqual(self.query('SELECT promise_chat_id,claim_run,unit_id FROM schedule ORDER BY ordinal'),
                         [('42', None, None), (None, 'r', 'agent-1')])
        self.assertEqual(self.query('SELECT count(*) FROM wake'), [(4,)])
        self.assertEqual(self.query('SELECT decision FROM forge_review'), [('defer',)])
        self.assertEqual(self.query('SELECT kind FROM task_event ORDER BY kind'), [('agent_finished',), ('intent',), ('start',)])
        self.assertEqual(self.query('''SELECT t.chat_id,u.unit_id,u.status FROM task t JOIN forge_unit u USING(task_id)
                                   JOIN core_event c USING(task_id,unit_id) WHERE u.document='result.json' '''),
                         [('-10', 'agent-1', 'done')])
        self.assertEqual(self.query('SELECT * FROM delivery'), [])

    def test_verification_evidence_is_separate_from_report(self):
        folder = self.base / FORGE / 'reviews/review-a/verification'
        evidence = folder/'evidence'
        evidence.mkdir(parents=True)
        log = 'check-000-' + 'a'*64 + '.txt'
        report = json.dumps(dict(status='passed', verification_id='verify-1', result_sha256='result',
                                 logs=[dict(file=log)]))
        (folder/'report.json').write_text(report)
        self.scan()
        sql = 'SELECT document,status FROM forge_review ORDER BY document'
        self.assertEqual(self.query(sql), [('verification/report.json','passed')])
        self.db.execute('DELETE FROM record')
        (evidence/'report.json').write_text(report)
        (evidence/log).write_bytes(b'log')
        self.scan()
        self.assertEqual(self.query(sql), [('verification/evidence/report.json','passed'),
                                           ('verification/report.json','passed')])
        self.assertEqual(self.query('SELECT DISTINCT verification_id,result_sha256 FROM forge_review'),
                         [('verify-1','result')])
        self.assertEqual(self.db.execute('SELECT count(*) FROM record WHERE path LIKE ?',
                                         ('%/evidence/'+log,)).fetchone(), (1,))

    def test_malformed_records_are_not_partial_success(self):
        with self.assertRaises(ValueError):
            self.add('memory/tasks.json', '[{"id":"ok","kind":"note","status":"done"},null]')
        self.assertFalse(self.query('SELECT * FROM schedule'))
        with self.assertRaises(ValueError):
            self.add(TASK, '---\nid: "case-1"\nid: "case-2"\n---\n')
        self.assertFalse(self.query('SELECT * FROM task'))
        self.assertEqual(self.query('SELECT count(*) FROM record WHERE issue IS NOT NULL'), [(2,)])
