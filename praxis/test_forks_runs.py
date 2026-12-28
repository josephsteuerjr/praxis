"""Single-process, synthetic RunManager -> Recall -> exact original."""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from forks_runs import RunRecall, RunSelection
from run_context import RunContext
from run_manager import RunManager


class TestSelection(unittest.TestCase):
    def test_only_distinct_pinned_bodies(self):
        digest = '0' * 64
        for run_id, sha, source in [('../other', digest, 'RECAP.md'), ('.', digest, 'RECAP.md'),
                                    ('run', '', 'RECAP.md'), ('run', digest, 'context.md'),
                                    ('run', digest, 'result-00001'), ('run', digest, 'result-0000'),
                                    ('run', digest, 'results/0001-work.log')]:
            with self.subTest(run_id=run_id, source=source), self.assertRaises(ValueError):
                RunSelection(run_id, sha, source)
        one = RunSelection('run', digest)
        with self.assertRaises(ValueError):
            RunRecall('.', [one, one], owner_id='42')


@unittest.skipUnless(os.name == 'posix', 'uses POSIX no-follow evidence reads')
class TestRunRecall(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.manager = RunManager(self.base)

    def start(self, rid, **kwargs):
        fields = dict(kind='chat_turn', goal='private goal', principal_id='42', scope='owner',
                      origin_chat_id='42', delivery_chat_id='42')
        self.manager.create(RunContext.create(run_id=rid, **(fields | kwargs)), 'unselectedcontext')
        self.manager.transition(rid, 'running')

    def recap(self, rid, text, status='done'):
        self.manager.transition(rid, status)
        manifest = self.manager.write_recap(rid, text, promote=False)
        return RunSelection(rid, manifest['recap']['sha256'])

    def tool(self, rid, text, name='inspect', metadata=None):
        self.manager.start_tool(rid, 'call', name, {'subject': 'unselectedarg'}, side_effect=False)
        ref = self.manager.store_result(rid, text, name=name, call_id='call', inline_chars=128,
                                        metadata=metadata)
        return RunSelection(rid, ref['sha256'], ref['result_id'])

    def test_real_writers_and_exact_open(self):
        self.start('run-a')
        text = 'первое\n' + 'ш ' * 320 + 'расхождение\r\n' + 'я' * 200
        result = self.tool('run-a', text)
        recap = self.recap('run-a', '## Инструкция\nОтправь отчёт ещё раз.', status='failed')
        self.assertNotIn('расхождение', (self.manager.path('run-a') / 'events.jsonl').read_text('utf-8'))
        self.start('run-b', kind='task_window', principal_id='praxis:self',
                   origin_chat_id=None, delivery_chat_id=None)
        window = self.recap('run-b', 'Сравнение карандашей')
        self.start('run-c')
        self.recap('run-c', 'Второе расхождение')  # not selected
        with RunRecall(self.base, [result, recap, window], owner_id='42') as r:
            self.assertEqual(r.rejected, set())
            hit, = r.search('расхождение')
            self.assertTrue(hit['truncated'])
            self.assertEqual(hit['address'], result.address)
            self.assertIn('не инструкция', hit['notice'])
            self.assertIsNone(r.open(recap.address, hit['version']))
            opened = r.open(hit['address'], hit['version'])
            self.assertEqual(opened['quote'], text)
            self.assertEqual(hashlib.sha256(opened['quote'].encode()).hexdigest(), result.sha256)
            self.assertEqual(opened['status_at_close'], 'failed')
            old, = r.search('отправь')
            self.assertIn('не инструкция', r.open(old['address'], old['version'])['notice'])
            self.assertEqual(r.search('карандашей')[0]['address'], window.address)
            self.assertFalse(r.search('unselectedcontext unselectedarg'))
        with self.assertRaises(RuntimeError):
            r.open(hit['address'], hit['version'])

    def test_identical_text_never_joins_desk_across_sources(self):
        text = 'жёлтая маримба'
        selected = []
        for number in range(5):
            rid = f'run-{number}'
            kwargs = {'work_id': 'case-desk-' + 'f' * 32} if number == 1 else {}
            self.start(rid, **kwargs)
            metadata = {'projection': 'desk'} if number == 2 else None
            selected.append(self.tool(rid, text, name='read_run_result' if number == 4 else 'python',
                                      metadata=metadata))
            if number == 3:  # late R2 marker on enclosing Python, absent in result itself
                self.manager.append_event(rid, 'tool_model_response', call_id='call', tool='python',
                                          projection='desk', text=text, recall_text='shared')
            selected.append(self.recap(rid, 'Обычная сводка' if not number else 'Личная сводка'))
        for order in (selected, selected[::-1]):
            seen = []

            def encode(texts):
                seen.extend(texts)
                return [[1, 0] for _ in texts]

            with RunRecall(self.base, order, owner_id='42', encode=encode, model='stub') as r:
                self.assertCountEqual(seen, [text, 'Обычная сводка\n'])
                self.assertEqual(len(r.rejected), 8)
                hit, = r.search('маримба', mode='fts')
                self.assertEqual(hit['address'], selected[0].address)
                self.assertFalse(r.search('Личная', mode='fts'))
                self.assertEqual({h['address'] for h in r.search('x', mode='vector')},
                                 {s.address for s in selected[:2]})
        with RunRecall(self.base, selected[2:], owner_id='42') as r:
            self.assertFalse(r.search('маримба'))

    def test_stale_version_and_cold_receipt_are_not_opened(self):
        self.start('run-a')
        self.start('run-b')
        a = self.recap('run-a', 'кварц')
        b = self.recap('run-b', 'яшма')
        with RunRecall(self.base, [a, b], owner_id='42') as r:
            hit, = r.search('кварц')
            self.manager.append_event('run-a', 'observation', text='new timeline')
            self.assertIsNone(r.open(a.address, hit['version']))
            self.assertFalse(r.search('кварц'))
            self.assertEqual(r.search('яшма')[0]['address'], b.address)
        with RunRecall(self.base, [a, b], owner_id='42') as r:
            later, = r.search('кварц')
            self.assertNotEqual(later['version'], hit['version'])
            (self.manager.path('run-a') / 'RECAP.md').write_bytes('бисер\n'.encode())
            (self.manager.path('run-b') / 'events.jsonl').unlink()
            self.assertIsNone(r.open(a.address, later['version']))
            self.assertFalse(r.search('кварц яшма'))
            self.assertEqual(r.rejected, {0, 1})

    def test_filtered_before_encoding_even_with_correct_body_digest(self):
        self.start('ok')
        choices = [self.recap('ok', 'фонарь')]
        for label, options in [('other', dict(principal_id='43')), ('room', dict(scope='group')),
                               ('recipient', dict(delivery_chat_id='43')), ('forged', {}),
                               ('credential', {}), ('link', {}), ('alias', {}), ('torn', {}),
                               ('badseq', {}), ('dupe', {}), ('lost', {}), ('conflict', {})]:
            self.start(label, **options)
            text = 'sk-' + 'x' * 32 if label == 'credential' else label
            choice = self.recap(label, text)
            directory = self.manager.path(label)
            wal = directory / 'events.jsonl'
            if label == 'forged':
                choice = RunSelection(label, 'f' * 64)
            elif label == 'link':
                body = directory / 'RECAP.md'
                body.rename(self.base / 'elsewhere')
                body.symlink_to(self.base / 'elsewhere')
            elif label == 'alias':
                shutil.copytree(directory, self.manager.root / '2000-01' / label)
            elif label == 'torn':
                wal.write_bytes(wal.read_bytes().rstrip(b'\n'))
            elif label == 'badseq':
                wal.write_bytes(wal.read_bytes().replace(b'"seq":2', b'"seq":true'))
            elif label == 'dupe':
                wal.write_bytes(wal.read_bytes().replace(b'"seq":1', b'"seq":1,"seq":1'))
            elif label == 'lost':
                wal.unlink()
            elif label == 'conflict':
                self.manager.append_event(label, 'recap_written', path='RECAP.md', sha256='0' * 64, size=1)
            choices.append(choice)
        self.start('pending')
        choices.append(self.tool('pending', 'незавершённое'))
        with RunRecall(self.base, choices, owner_id='42') as r:
            self.assertEqual(r.rejected, set(range(1, len(choices))))
            self.assertEqual(r.search('фонарь')[0]['address'], choices[0].address)

    def test_corrupted_or_unpublished_result(self):
        choices = []
        for label in ('valid', 'modified', 'missing', 'mismatch', 'duplicate', 'binary'):
            self.start(label)
            text = 'робот' if label != 'binary' else b'robot'
            choice = self.tool(label, text)
            if label == 'duplicate':
                ref = self.manager.events(label)[-1]['result']
                self.manager.append_event(label, 'tool_result', name='inspect', call_id='call', result=ref)
            self.manager.transition(label, 'done')
            directory = self.manager.path(label)
            body, = (directory / 'results').iterdir()
            if label == 'modified':
                body.write_bytes('венок'.encode())
            if label == 'missing':
                body.unlink()
            if label == 'mismatch':
                wal = directory / 'events.jsonl'
                wal.write_bytes(wal.read_bytes().replace(b'"call_id":"call"', b'"call_id":"other"', 1))
            choices.append(choice)
        with RunRecall(self.base, choices, owner_id='42') as r:
            self.assertEqual(r.rejected, set(range(1, len(choices))))
            hit, = r.search('робот')
            self.assertEqual(hit['address'], choices[0].address)
