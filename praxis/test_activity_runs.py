"""Synthetic RunManager journals only, no live runner, profile or archive access."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import activity_runs as runs
from run_context import RunContext
from run_manager import RunManager
from run_retention import ArchiveLocator


class ActivityRuns(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(sandbox.cleanup)
        self.base = Path(sandbox.name)
        self.manager = RunManager(self.base, archive_root=self.base / 'cold')
        notice = patch('run_manager._activity_notice', None)
        notice.start()
        self.addCleanup(notice.stop)
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('PRAGMA foreign_keys=ON; CREATE TABLE record(id INTEGER PRIMARY KEY, path, line);'
                              + runs.SCHEMA)

    def load(self):
        for path, fmt in runs.files(self.base):
            relative = path.relative_to(self.base).as_posix()
            if fmt == 'jsonl':
                entries = enumerate(map(json.loads, path.read_bytes().split(b'\n')[:-1]), 1)
            elif fmt == 'json':
                entries = [(0, json.loads(path.read_bytes()))]
            else:
                self.assertEqual(fmt, 'blob')
                entries = [(0, None)]
            for line, value in entries:
                key = self.db.execute('INSERT INTO record(path,line) VALUES (?,?)', (relative, line)).lastrowid
                runs.index(self.db, key, relative, line, value)
        self.assertEqual(self.rows('PRAGMA foreign_key_check'), [])

    def rows(self, sql):
        return self.db.execute(sql).fetchall()

    def start(self, rid, kind='chat_turn', **kwargs):
        ctx = RunContext.create(run_id=rid, kind=kind, principal_id='praxis:self', scope='group',
                                goal='fixture', **kwargs)
        self.manager.create(ctx, 'synthetic context')
        self.manager.transition(rid, 'running')
        return self.manager.path(rid)

    def test_writer_formats_links_outcomes_and_cascade(self):
        m = self.manager
        path = self.start('x', origin_chat_id=-42, delivery_chat_id=-43, origin_message_ids=[7, 9],
                          work_id='w', work_alarm_id='a', forge_task_id='f')
        m.append_event('x', 'model_started', call_id='m')
        m.append_event('x', 'model_completed', call_id='m', model='vision', duration_ms=8,
                       usage={'in': 0, 'out': 57, 'cache_read': 80})
        m.append_event('x', 'model_failed', call_id='next', error='TimeoutError', group_not_dispatched=True)
        m.start_tool('x', 'c', 'coding_session', {'task_id': 'f', 'action': 'list'}, side_effect=False)
        ref = m.store_result('x', 'synthetic result', call_id='c', name='coding_session',
                             metadata={'outcome': 'failed', 'projection': 'memory_navigate'})
        artifact = m.store_artifact('x', b'\x00\xff', name='image.png')
        m.append_event('x', 'work_exit_subject', subject='w')
        m.transition('x', 'failed', reason='not ready')
        m.write_recap('x', 'terminal recap')
        self.load()
        self.assertEqual(self.rows('SELECT kind,status,chat_id,delivery_chat_id,work_id,work_alarm_id,'
                                   'forge_task_id,reason,recap_status FROM run'),
                         [('chat_turn', 'failed', '-42', '-43', 'w', 'a', 'f', 'not ready', 'written')])
        self.assertEqual(self.rows('SELECT chat_id,message_id FROM run_origin ORDER BY position'),
                         [('-42', 7), ('-42', 9)])
        self.assertEqual(self.rows('SELECT model,duration_ms,input_tokens,output_tokens FROM step WHERE model IS NOT NULL'),
                         [('vision', 8, 0, 57)])
        self.assertEqual(self.rows('SELECT error,not_dispatched FROM step WHERE error IS NOT NULL'), [('TimeoutError', 1)])
        self.assertEqual(self.rows('SELECT a.tool,b.outcome,b.projection,b.result_id,b.body_sha256,f.kind '
                                   'FROM step a JOIN step b USING(run_id,bucket,call_id) '
                                   'JOIN run_file f ON (f.run_id,f.bucket,f.body_path)=(b.run_id,b.bucket,b.body_path) '
                                   "WHERE a.kind='tool_started' AND b.kind='tool_result'"),
                         [('coding_session', 'failed', 'memory_navigate', ref['result_id'], ref['sha256'], 'result')])
        self.assertEqual(self.rows("SELECT body_path,artifact_id FROM run_file WHERE kind='artifact'"),
                         [(artifact['path'], artifact['artifact_id'])])
        self.assertEqual(self.rows('SELECT field,target FROM run_link ORDER BY field'), [('args.task_id', 'f'), ('subject', 'w')])
        self.assertEqual(self.rows('SELECT count(*) FROM step'), [(len((path / 'events.jsonl').read_bytes().splitlines()),)])
        self.assertTrue(self.db.in_transaction)
        self.db.execute('DELETE FROM record')
        for table in ('run', 'step', 'run_origin', 'run_link', 'run_file'):
            self.assertEqual(self.rows('SELECT * FROM ' + table), [])

    def test_orphan_wal_unpublished_tail_nonterminal_and_no_inferred_delivery(self):
        m = self.manager
        directory = self.start('live', kind='wake', hourly_pulse_id='hour')
        before = (directory / 'manifest.json').read_bytes()
        m.start_tool('live', 'a', 'telegram_account', {'params': {'_praxis_redacted': {'schema': 'v2'}}})
        m.store_result('live', 'uncertain', name='telegram_account-uncertain-error', call_id='a',
                       event_kind='tool_uncertain_error')
        m.transition('live', 'in_doubt')
        (directory / 'manifest.json').write_bytes(before)
        orphan = self.start('orphan')
        m.start_tool('orphan', 'a', 'telegram.deliver')
        m.store_result('orphan', '{"silent":true}', name='telegram-delivery', call_id='a')
        m.append_event('orphan', 'new_event_kind', projection='desk')
        (orphan / 'manifest.json').unlink()
        self.load()
        self.assertEqual(self.rows('SELECT kind,status,hourly_pulse_id FROM run'), [('wake', 'running', 'hour')])
        self.assertEqual(self.rows('SELECT step.kind FROM step JOIN run USING(run_id,bucket) '
                                   'WHERE seq>event_seq ORDER BY seq'),
                         [('tool_started',), ('tool_uncertain_error',), ('status_changed',)])
        self.assertCountEqual(self.rows('SELECT run_id,outcome FROM step WHERE outcome IS NOT NULL'),
                              [('orphan', 'unknown'), ('live', 'in_doubt')])
        self.assertEqual(self.rows("SELECT projection FROM step WHERE kind='new_event_kind'"), [('desk',)])
        self.assertEqual((directory / 'manifest.json').read_bytes(), before)
        self.assertIn(b'_praxis_redacted', (directory / 'events.jsonl').read_bytes())

    def test_archive_sidecar_and_retained_manifest_are_not_hot_bodies(self):
        path = self.start('old')
        ref = self.manager.store_result('old', 'cold', name='log')
        self.manager.transition('old', 'done')
        (path / ref['path']).unlink()
        locator = ArchiveLocator('old', 'result', ref['result_id'], ref['path'], 'objects/cold',
                                 ref['sha256'], 4, ref['sha256'], 4, '2026-01-02T03:04:05Z')
        sidecars = path / 'archive-locators'
        sidecars.mkdir()
        (sidecars / (ref['result_id'] + '.json')).write_text(json.dumps(locator.to_dict()), encoding='utf-8')
        (path / 'events.jsonl').unlink()
        self.load()
        self.assertEqual(self.rows('SELECT status FROM run'), [('done',)])
        self.assertEqual(self.rows('SELECT * FROM step'), [])
        self.assertEqual(self.rows('SELECT kind,result_id,body_path,body_size FROM run_file WHERE result_id IS NOT NULL'),
                         [('archive_locator', ref['result_id'], ref['path'], 4)])

    def test_discovery_missing_roots_duplicates_large_blobs_and_stages(self):
        self.assertEqual(list(runs.files(self.base)), [])
        path = self.start('local')
        duplicate = self.manager.root / 'imported' / 'local'
        duplicate.mkdir(parents=True)
        (duplicate / 'manifest.json').write_bytes((path / 'manifest.json').read_bytes())
        (path / 'results' / '.result.tmp').touch()
        (path / 'artifacts' / 'other').touch()
        with (path / 'results' / '0007-large.log').open('wb') as out:
            out.truncate(20 * 1024 * 1024)
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('unexpected discovery read')):
            listing = {p.name: fmt for p, fmt in runs.files(self.base)}
        self.assertEqual(listing, {'manifest.json': 'json', 'events.jsonl': 'jsonl', 'context.md': 'blob',
                                   '0007-large.log': 'blob', 'other': 'blob'})
        self.load()
        self.assertEqual(self.rows('SELECT count(DISTINCT bucket) FROM run'), [(2,)])
        self.assertEqual(self.rows("SELECT result_id FROM run_file WHERE kind='result'"), [('result-0007',)])

    def test_symlinks_are_not_discovered(self):
        path = self.start('source')
        try:
            (path / 'RECAP.md').symlink_to(path / 'context.md')
            (path.parent / 'alias').symlink_to(path, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f'symlinks unavailable: {exc}')
        self.assertEqual({p.parent for p, _ in runs.files(self.base)}, {path})
        self.assertNotIn(path / 'RECAP.md', dict(runs.files(self.base)))

    def test_malformed_binding_does_not_invent_step_or_origin(self):
        for row in ({'kind': 'x', 'seq': False}, {'seq': 2**64, 'kind': 'x'},
                    {'seq': 1, 'kind': 'tool_result', 'call_id': 'a', 'result': {'call_id': 'b'}},
                    {'seq': 1, 'kind': 'x', 'run_id': 'other'}, {'seq': 1, 'kind': 'x', 'tool': ['bad']}):
            with self.assertRaises(ValueError):
                runs.index(self.db, 1, 'memory/runs/b/r/events.jsonl', 1, row)
        with self.assertRaises(ValueError):
            runs.index(self.db, 2, 'memory/runs/b/r/manifest.json', 0,
                       {'status': 'paused', 'context': {'kind': 'wake', 'run_id': 'r', 'origin_message_ids': '1'}})
        self.assertFalse(self.rows('SELECT * FROM step'))
        self.assertFalse(self.rows('SELECT * FROM run'))

    def test_attempt_prefers_last_resolution_without_losing_earlier_observations(self):
        path = self.start('resolve')
        for i, (kind, call) in enumerate([('tool_started','a'), ('tool_uncertain_error','a'),
                ('tool_reconciled','a'), ('tool_started','b'), ('tool_failed','b'),
                ('tool_completed','b'), ('tool_started','c'), ('telegram_media_permanently_refused','c')], 1):
            rid = self.db.execute('INSERT INTO record(path,line) VALUES(?,?)', ('wal',i)).lastrowid
            runs.index(self.db, rid, (path/'events.jsonl').relative_to(self.base).as_posix(), i,
                       dict(seq=i, kind=kind, call_id=call, outcome='not_applied' if i==3 else None))
        self.assertEqual(self.rows('SELECT result_seq,outcome FROM attempt ORDER BY start_seq'),
                         [(3,'not_applied'),(6,'completed'),(8,'refused')])
        self.assertEqual(self.rows('SELECT count(*) FROM step'), [(8,)])

    def test_large_error_keeps_source_address_not_a_fabricated_prefix(self):
        path = self.start('x')
        error = 'error payload' * 10000
        self.manager.append_event('x', 'tool_failed', tool='inspect', error=error)
        self.load()
        item, = self.rows('SELECT path,line,outcome,error,oversized_fields FROM step JOIN record ON record_id=id '
                          "WHERE kind='tool_failed'")
        relative, line, outcome, text, oversized = item
        self.assertEqual((outcome, text, oversized), ('failed', None, 1))
        self.assertEqual(self.base / relative, path / 'events.jsonl')
        self.assertEqual(json.loads((self.base / relative).read_bytes().splitlines()[line - 1])['error'], error)
