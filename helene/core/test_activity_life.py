"""Synthetic Activity 5 source and SQL checks. No Praxis runtime or profile."""
import json
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch

import activity_life as life


DAY = 'life/events/2026-01-02.jsonl'
GROUP = 'groups/-8-0123456789/archive.jsonl'


class ActivityLife(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.raw, self.lookups = {}, []
        self.db.create_function('original', 1, self.original)
        self.db.executescript('PRAGMA foreign_keys=ON; CREATE TABLE record(id INTEGER PRIMARY KEY);'
                              + life.SCHEMA)

    def original(self, rid):
        self.lookups.append(rid)
        return self.raw[rid]

    def put(self, rel, row):
        rid = len(self.raw) + 1
        self.db.execute('INSERT INTO record VALUES(?)', (rid,))
        self.raw[rid] = row if isinstance(row, str) else json.dumps(row, ensure_ascii=False)
        life.index(self.db, rid, 'memory/' + rel, 1 if rel.endswith('.jsonl') else 0, row)
        return rid

    def sql(self, query):
        return self.db.execute(query).fetchall()

    def test_inventory_and_cascade(self):
        sources = {
            DAY: {'kind': 'internal', 'id': 'ev', 'refs': ['x']},
            GROUP: {'kind': 'topic', 'peer_id': '-8', 'topic_id': 3},
            'life/places.json': {'-8__topic__2': '-8'},
            'mailbox.json': {'ab': {'subject': 'hello'}},
            'notes/events.jsonl': {'note_id': 'n', 'event_type': 'closed'},
            'self/turns-2026-01.jsonl': {'ts': '2026-01-02T00:00:00Z', 'meta': {}},
            'self/rooms/-8/turns-2026-01.jsonl': {'ts': '2026-01-02T00:00:00Z', 'meta': {}},
            '.state/turns.jsonl': {'ts': 1234}, '.state/turns.quarantine-20260102T113233Z.jsonl': {'ts': 2345},
            '.buffers/9.json': '["one", "two"]',
            'life/archive-repair/-8/id.json': '{"selection":"id","payload":{"chat":"-8"}}',
        }
        texts = ('home', 'graph', 'reflections', '.summaries/9', '.scratch/-8', 'journal/2026-01-02',
                 'people/test', 'rooms/-8', 'notes/test', 'dialogues/9', 'life/compacts/9/c',
                 'life/compacts/_history/9/c.20260101', 'life/episodes/9/e', 'life/claims/clm',
                 'life/patches/mpt', 'life/reflections/rr', 'life/archive-repair/-8/id')
        sources.update({f'{s}.md': f'{s} all labels: [private]' for s in texts})
        others = ('groups/MAP.md', 'groups/-8/MAP.md', 'runs/a/b/events.jsonl',
                  '.state/turns.jsonl.tmp', '.state/other.jsonl', 'config.json', 'site/9.md',
                  'life/events/unfinished.tmp', 'life/compacts/9/c.md.tmp', 'self/observations.jsonl')
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            base = Path(temp)
            self.assertEqual(list(life.files(base)), [])
            for rel in (*sources, *others):
                file = base / 'memory' / rel
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
            discovered = list(life.files(base))
            self.assertCountEqual([path.relative_to(base / 'memory').as_posix() for path, _ in discovered], sources)
            for path, fmt in discovered:
                self.assertTrue(path.is_absolute())
                rel = path.relative_to(base / 'memory').as_posix()
                self.assertEqual(fmt, 'text' if isinstance(sources[rel], str) else path.suffix[1:])
                self.put(rel, sources[rel])
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.sql('SELECT count(*) FROM document'), [(len(texts)+2,)])
        self.assertEqual(self.sql('SELECT count(*) FROM lived_turn'), [(4,)])
        self.assertEqual(self.sql('SELECT place FROM life_place'), [('-8',)])
        self.db.execute('DELETE FROM record')
        for table, in self.sql("SELECT name FROM sqlite_master WHERE type='table'"):
            self.assertEqual(self.sql(f'SELECT count(*) FROM "{table}"'), [(0,)], table)

    def test_link_and_unreadable_root_are_not_an_empty_snapshot(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            base = Path(temp)
            (base / 'memory').mkdir()
            real = Path.lstat
            for failure in (PermissionError, ValueError):
                def inspect(path):
                    if path.name != 'life':
                        return real(path)
                    if failure is PermissionError:
                        raise PermissionError
                    return type('Link', (), {'st_mode': stat.S_IFLNK})()
                with patch.object(Path, 'lstat', inspect), self.assertRaises(failure):
                    list(life.files(base))

    def test_historical_revisions_not_current_claims(self):
        row = dict(kind='conversation_message', source='telegram', chat_id='-8', actor='a', direction='in')
        self.put(DAY, dict(row, id='a', source_id='5', meta={'is_dm': False}, text='first'))
        self.put(DAY, dict(row, id='b', source_id='5:edit:v1', chat_id='-8__topic__7', text='second'))
        self.put(DAY, dict(row, id='c', source_id='5:delete', text='removed'))
        self.put(DAY, dict(row, id='d', source_id='5', text='legacy number alone'))
        self.put(DAY, dict(row, id='d', source='matrix', source_id='5:delete', text='other chat'))
        self.put(DAY, {'id': 'x', 'kind': 'reflection', 'text': 'not speech'})
        self.assertEqual(self.sql('SELECT event_id,chat_id,revision,text FROM life '
                                  "WHERE peer_id='-8' AND message_id=5 ORDER BY record_id"),
                         [('a', '-8', 'original', 'first'), ('b', '-8__topic__7', 'edit', 'second'),
                          ('c', '-8', 'delete', 'removed')])
        self.assertEqual(self.sql('SELECT count(*) FROM life WHERE message_id IS NULL'), [(3,)])
        common = dict(peer_id='-8', message_id=5, topic_id=7, kind='message', edited_at='2026-01-02',
                      origin='live', text='archive', reply_to_message_id=4)
        self.put(GROUP, dict(common, life_source=dict(source_id='5', direction='in', line='a: archive')))
        self.put(GROUP, dict(common, origin='backfill'))
        self.put(GROUP, dict(peer_id='-8', message_id=5, kind='deletion', deleted_at='2026-01-03'))
        self.assertEqual(self.sql('SELECT revision,reply_to_message_id,text FROM telegram_archive ORDER BY record_id'),
                         [('original', 4, 'archive'), ('edit', 4, 'archive'), ('delete', None, None)])
        self.assertEqual(self.lookups, [])

    def test_life_references_and_rewritten_summary(self):
        self.put(DAY, {'kind': 'conversation_message', 'id': 'a', 'text': 'a: before'})
        header = '<!-- praxis-compact: {"id":"c","chat_id":"-8","source_event_ids":["a"]} -->\n'
        self.put('life/compacts/_history/-8/c.old.md', header + 'v1')
        self.put('life/compacts/-8/c.md', header + 'v2')
        self.assertEqual(self.sql('SELECT d.kind,d.chat_id,substr(d.text,-2),e.text FROM document d '
                                  'JOIN life_ref r USING(record_id) JOIN life e ON e.event_id=r.target_id '
                                  "WHERE d.doc_id='c' AND r.field='source_event_ids' ORDER BY d.record_id"),
                         [('compact_history', '-8', 'v1', 'a: before'), ('compact', '-8', 'v2', 'a: before')])

    def test_laziness_without_prefix_search(self):
        huge = 'Ж\u2028' * 40_000 + 'full tail!'
        a = self.put(DAY, dict(kind='other', id='z', text=huge))
        b = self.put(GROUP, dict(peer_id='-8', kind='message', message_id=45, text=huge))
        c = self.put('people/long.md', huge)
        d = self.put('mailbox.json', {'abcd': {'body': huge, 'draft': 'draft', 'status': 'send_unknown'},
                                     'wxyz': {'body': 'other', 'draft': huge}})
        for table in ('life', 'telegram_archive', 'document'):
            self.assertEqual(self.sql(f'SELECT text_chars FROM {table}'), [(len(huge),)])
            self.assertEqual(self.sql(f'SELECT inline_text FROM {table}_data'), [(None,)])
        self.assertEqual(self.sql("SELECT reported_status FROM mail WHERE mail_hash='abcd'"), [('send_unknown',)])
        self.assertFalse(self.lookups)
        for table, expected in (('life', a), ('telegram_archive', b), ('document', c)):
            self.assertEqual(self.sql(f"SELECT record_id FROM {table} WHERE instr(text,'full tail!')"),
                             [(expected,)])
        self.assertEqual(self.sql('SELECT body,draft FROM mail ORDER BY mail_hash'), [(huge, 'draft'), ('other', huge)])
        self.assertEqual(self.lookups, [a,b,c,d,d])

    def test_turn_summary_is_not_output_and_note_close_does_not_rewrite(self):
        self.put('.state/turns.jsonl', dict(kind='chat', chat_id='4', scope='owner', ts=123,
                                            run_id='r', delivery='authored', out='draft', note='private'))
        self.put('self/rooms/-8/turns-2026-01.jsonl', dict(ts='2026-01-01T00:00:00Z', text='line',
                 meta=dict(turn_kind='chat', run_id='s', delivery='accepted', summary='short',
                           origin=dict(chat_id='-8', scope='group'))))
        self.assertEqual(self.sql('SELECT bucket,chat_id,run_id,reported_delivery,authored_output,note,'
                                  'archived_summary FROM lived_turn ORDER BY record_id'),
                         [('hot', '4', 'r', 'authored', 'draft', 'private', None),
                          ('archive', '-8', 's', 'accepted', None, None, 'short')])
        self.put('notes/events.jsonl', dict(note_id='n', event_type='written', text='question', scope='run', run_id='r'))
        self.put('notes/events.jsonl', dict(note_id='n', event_type='closed', reason='done'))
        self.assertEqual(self.sql('SELECT event_type,text,reason FROM note_event ORDER BY record_id'),
                         [('written', 'question', None), ('closed', None, 'done')])

    def test_malformed_rows_fail_before_inserting_facts(self):
        for source, row in ((DAY, {}), (DAY, {'id': 'i', 'kind': 'k', 'actor': {}}),
                            (DAY, {'id': 'i', 'kind': 'k', 'refs': ['x', {}]}),
                            (GROUP, {'kind': 'message', 'peer_id': '-8', 'message_id': 2**70}),
                            ('life/places.json', {'a': 'b', 'c': None}),
                            ('life/claims/c.md', '<!-- praxis-claim: {broken} -->'),
                            ('mailbox.json', {'a': {}, 'b': []}), ('.buffers/x.json', '[42]')):
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.put(source, row)
        for table in ('life', 'life_ref', 'telegram_archive', 'document', 'life_place', 'mail'):
            self.assertEqual(self.sql(f'SELECT count(*) FROM {table}'), [(0,)])
