"""One-process POSIX rehearsal tests. No runner import, clients or model calls."""
import ast
from collections import Counter
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import archive_repair
import forks_rehearse as rehearsal
import forks_service as svc
import group_context as gc
import memory_life as ml
import telegram_routes
from test_coverage_vs_current import Base, ROOM, OTHER


@unittest.skipUnless(os.name == 'posix', 'local POSIX service leases')
class Rehearsal(Base):
    def setUp(self):
        super().setUp()
        self.root = ml.MEM_DIR
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=self.root,
                                         GROUPS_DIR=self.root / 'groups',
                                         STATE_DIR=self.root / '.state/group_context', _KEY_CACHE={}))
        self.enterContext(patch.object(archive_repair, 'BASE', self.tmp))

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(json.dumps(value), encoding='utf8')
        return path

    def test_mixed_legacy_to_projection_to_legacy_to_projection(self):
        rehearsal._seed(self.root)
        before = rehearsal._manifest(self.root)
        counts, errors = Counter(), Counter()
        rehearsal._cycle(self.root, counts, errors)
        self.assertEqual(errors, {})
        self.assertEqual((counts['active_checks'], counts['legacy_checks'], counts['verify']), (2, 1, 2))
        self.assertEqual((counts['places'], counts['covered'], counts['current'], counts['hot']), (3, 2, 6, 5))
        self.assertEqual((counts['legacy_compacts'], counts['compacts'], counts['frontier']), (1, 2, 1))
        self.assertEqual(counts['archive_rows'], 1)
        self.assertEqual(rehearsal._manifest(self.root), before)
        with svc.service():
            self.assertNotIn('Original source-free note', ml.context_summary('-111'))

    def test_copy_only_reads_migration_inputs_and_detects_a_changed_prefix(self):
        self._msg(1, 'synthetic')
        self.write('.state/forks-selection.jsonl', ['synthetic'])
        self.write('.state/other.key', ['excluded'])
        self.write('.state/life/formation.request.json', {'proposal': 1})
        self.write('runs/closed.jsonl', ['excluded'])
        self.write('life/archive-repair/peer/receipt.md', ['synthetic'])
        original = rehearsal._manifest(self.root)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'memory'
            rehearsal._copy(self.tmp, target)
            self.assertEqual(original, rehearsal._manifest(target))
            self.assertIn(Path('.state/forks-selection.jsonl'), original)
            self.assertIn(Path('life/archive-repair/peer/receipt.md'), original)
            for name in ('.state/other.key', 'runs/closed.jsonl', '.state/life/formation.request.json'):
                self.assertFalse((target / name).exists())
            first = next(ml.EVENTS_DIR.glob('*.jsonl'))
            self.assertFalse(first.samefile(target / first.relative_to(self.root)))
            original_manifest = rehearsal._manifest
            def mutate(*args, **kwargs):
                answer = original_manifest(*args, **kwargs)
                if args[0] == self.root:
                    first.write_bytes(first.read_bytes().replace(b'synthetic', b'abcdefghi'))
                return answer
            with patch.object(rehearsal, '_manifest', side_effect=mutate), self.assertRaises(rehearsal.CopyChanged):
                rehearsal._copy(self.tmp, Path(directory) / 'again')

    def test_no_symlinked_inputs(self):
        self.root.mkdir(exist_ok=True)
        (self.root / 'life').symlink_to(self.tmp, target_is_directory=True)
        with self.assertRaises(rehearsal.UnsafeInput):
            rehearsal._manifest(self.root)

    def test_seed_never_uses_ambient_or_nonempty_root(self):
        with self.assertRaises(rehearsal.UnsafeInput):
            rehearsal._seed(Path('memory'))
        self.write('existing', {})
        with self.assertRaises(rehearsal.UnsafeInput):
            rehearsal._seed(self.root)

    def test_cli_sanitizes_exception_messages_and_output(self):
        def fail(*args):
            print('synthetic-secret')
            raise ValueError('forks: invalid canonical compact: synthetic-private-file')
        output, log = io.StringIO(), io.StringIO()
        with patch.object(rehearsal, '_run', side_effect=fail), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(log):
            status = rehearsal.main(['--synthetic', '--offline'])
        self.assertEqual(status, 1)
        self.assertEqual(log.getvalue(), '')
        self.assertEqual(json.loads(output.getvalue()), {'errors': {'MalformedCompact': 1}, 'counts': {}})

    def test_reuse_after_legacy_does_not_hide_cursor_only_bytes(self):
        self._msg(1, 'immutable')
        svc.maintain('enable')
        svc.maintain('rollback')
        state = ml._load_state(ROOM)
        state['hot'].append(dict(state['hot'][0], id='cursor-only', line='not imported'))
        ml._save_state(state)
        for action in ('verify', 'enable'):
            with self.assertRaisesRegex(ValueError, 'unreconciled bytes'):
                svc.maintain(action)
        self.assertEqual(svc._mode(self.root), 'legacy')
        self.assertEqual(ml.hot_records(ROOM)[-1]['line'], 'not imported')

    def test_bound_alias_unknown_to_old_runner_cannot_rebootstrap_after_rollback(self):
        alias = ROOM + '__topic__91'
        ml.bind_place(ROOM, [alias])
        self._msg(1, 'first')
        mirror = self.write('.buffers/' + alias + '.json', ['old mirror'])
        self.assertEqual(telegram_routes.place_of(alias), alias)
        self.assertEqual(ml.place_key(alias), ROOM)
        with self.assertRaisesRegex(RuntimeError, 'buffer migration'):
            svc.maintain('enable')
        state = ml._load_state(ROOM)
        ml._save_state(dict(state, bootstrap_v1=True))
        # Run just the real partitioner; importing the runner would start a client.
        source = Path(__file__).with_name('mtproto_runner.py')
        fn = next(node for node in ast.parse(source.read_bytes()).body
                  if isinstance(node, ast.FunctionDef) and node.name == '_restored_buffer_partition')
        scope = dict(memory_life=ml, telegram_routes=telegram_routes)
        exec(compile(ast.Module([fn], []), str(source), 'exec'), scope)
        self.assertEqual(scope[fn.name]({alias: ['stale']}), ({}, ((alias, ROOM),)))
        svc.maintain('enable')
        with svc.service():
            self._edit(1, 'corrected')
        done = svc.maintain('rollback')
        self.assertFalse(mirror.exists())
        saved = self.root / '.state' / done['backup'] / mirror.relative_to(self.root)
        self.assertEqual(json.loads(saved.read_bytes()), ['old mirror'])
        current = json.loads((mirror.parent / (ROOM + '.json')).read_bytes())
        self.assertEqual(current, ['Николай: corrected'])
        self.assertTrue(ml.bootstrap_legacy(ROOM, current)['already'])
        self.assertEqual(len(ml.iter_events()), 2)

    def test_one_shared_legacy_partition_matches_ordinary_reconstruction(self):
        a = self._msg(1, 'old')
        b = self._msg(2, 'covered')
        self._compact([a, b])
        self._edit(1, 'new')
        self._msg(1, 'other', chat=OTHER)
        self._msg(3, 'x' * 20001, chat=OTHER)
        evidence, groups = svc._legacy_inputs(self.root)
        for place in (ROOM, OTHER):
            with ml._state_write_guard(place):
                ordinary = ml._rebuild_state_locked(place, persist=False)
                with patch.object(ml, 'iter_events', side_effect=AssertionError('history scan')):
                    batched = ml._rebuild_state_locked(place, persist=False,
                                                       messages=groups[place], evidence=evidence)
            for key in ('hot', 'frontier', 'dedupe', 'bootstrap_v1'):
                self.assertEqual(ordinary[key], batched[key])
        with self.assertRaises(ValueError):
            ml._rebuild_state_locked(ROOM, messages=groups[ROOM], evidence=evidence)

    def test_corrupt_active_reader_is_not_passed_as_parity(self):
        self._msg(1, 'actual')
        counts, errors = Counter(), Counter()
        actual = ml.hot_records
        def broken(place):
            import forks_runtime
            return [] if forks_runtime.active() is not None else actual(place)
        with patch.object(ml, 'hot_records', side_effect=broken):
            rehearsal._cycle(self.root, counts, errors)
        self.assertEqual(errors, {'projection_hot': 2})

    def test_legacy_partition_fences_an_edit_after_the_proof(self):
        import memory_provenance as proof
        self._msg(1, 'before')
        old = proof.publication_evidence_index(self.root)
        day = next(ml.EVENTS_DIR.glob('*.jsonl'))
        day.write_bytes(day.read_bytes().replace(b'before', b'edited'))
        with patch.object(proof, 'publication_evidence_index', return_value=old), \
                self.assertRaisesRegex(proof.PublicationEvidenceChanged, 'journal changed'):
            svc._legacy_inputs(self.root)

    def test_formation_checkpoint_is_exported_without_losing_original(self):
        self._msg(1, 'first')
        old = {'schema': 1, 'processed_compacts': ['first'], 'last_run': None, 'custom': 23}
        path = self.write('.state/life/formation.json', old)
        svc.maintain('enable')
        checkpoint = {'id': 'fixture-run', 'source_ids': ['next'], 'stop_reason': 'done',
                      'created_at': '2026-01-01T00:00:00Z'}
        with svc.service():
            ml.append_event('reflection_run', source='formation', text='synthetic', refs=['next'],
                            meta={'run_id': checkpoint['id'], 'formation_checkpoint': checkpoint})
        done = svc.maintain('rollback')
        self.assertEqual(json.loads(path.read_bytes()), dict(old, last_run=checkpoint,
                                                             processed_compacts=['first', 'next']))
        saved = self.root / '.state' / done['backup'] / path.relative_to(self.root)
        self.assertEqual(json.loads(saved.read_bytes()), old)
