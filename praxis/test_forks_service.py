"""One-process, network-free lifecycle tests over independent POSIX lease fds."""
import ast
import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import forks_runtime as fr
import forks_service as service
import group_context as gc
import memory_life as ml
from test_coverage_vs_current import Base, OTHER, ROOM


@unittest.skipUnless(os.name == 'posix', 'service requires POSIX lease semantics')
class Lifecycle(Base):
    def setUp(self):
        super().setUp()
        self.state = ml.MEM_DIR / '.state'
        self.marker = self.state / 'forks.mode'
        self.db = self.state / 'forks2.sqlite3'
        self.enterContext(patch.multiple(gc, BASE=ml.BASE, MEM_DIR=ml.MEM_DIR,
                                         GROUPS_DIR=ml.MEM_DIR / 'groups',
                                         STATE_DIR=self.state / 'group_context'))

    def _file(self, name, data):
        path = ml.MEM_DIR / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(json.dumps(data), encoding='utf8')
        return path

    def test_no_implicit_import_or_cutover_under_service(self):
        with service.service() as first, service.service() as second:
            self.assertIsNone(first)
            self.assertIsNone(second)
            self._msg(1, 'legacy')
            with self.assertRaises(RuntimeError):
                service.maintain('enable')
        self.assertFalse(self.db.exists())
        self.assertFalse(self.marker.exists())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            service.main(['enable'])
        self.assertFalse(self.db.exists())

    def test_bad_marker_and_unknown_buffer_require_reconciliation(self):
        self._file('.buffers/' + ROOM + '.json', ['not yet migrated'])
        with self.assertRaisesRegex(RuntimeError, 'buffer'):
            service.maintain('enable')
        self.assertFalse(self.db.exists())
        self.marker.write_bytes(b'unknown')
        with self.assertRaises(RuntimeError), service.service():
            self.fail('unexpected default to legacy')

    def test_bootguard_refuses_downgrade_and_storage_refusal_is_not_a_bug_in_main(self):
        import bootguard
        self.state.mkdir(parents=True, exist_ok=True)
        self.marker.write_bytes(b'active\n')
        with patch.object(bootguard, 'BASE', self.tmp), patch.object(bootguard, '_git') as git:
            git.return_value.returncode = 1
            with self.assertLogs(bootguard.log, level='CRITICAL'):
                self.assertFalse(bootguard.rollback('old'))
            git.assert_called_once_with('cat-file', '-e', 'old:forks_service.py')
        with self.assertLogs('praxis-life', level='CRITICAL'), self.assertRaises(SystemExit) as exc:
            with service.runner():
                self.fail('empty database not usable')
        self.assertEqual(exc.exception.code, bootguard.MEMORY_UNAVAILABLE)
        self.marker.write_bytes(b'legacy\n')
        with self.assertRaisesRegex(RuntimeError, 'runner body'):
            with service.runner():
                raise RuntimeError('runner body')

    def test_real_entry_guards_around_synthetic_runner_and_mail(self):
        # Run the exact production script guards with isolated coroutine bodies.
        # No client creation, imports of bot credentials, or network activity.
        self._msg(1, 'message')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            service.main(['enable', '--offline'])
        self.assertEqual(json.loads(out.getvalue())['mode'], 'active')
        seen = []
        async def main():
            store = fr.active()
            self.assertIsNotNone(store)
            with self.assertRaisesRegex(RuntimeError, 'in progress'):
                service.maintain('rollback')
            seen.append(ml.hot_records(ROOM)[0]['line'])
            if len(seen) == 1:
                self._edit(1, 'new agreement')
            else:
                ml.append_event('mail_received', text='test receipt')
        for script in ('mtproto_runner.py', 'mailroom_bot.py'):
            path = Path(__file__).with_name(script)
            guard = ast.parse(path.read_bytes()).body[-1]
            self.assertIsInstance(guard, ast.If)
            exec(compile(ast.Module([guard], []), str(path), 'exec'),
                 {'__name__': '__main__', 'asyncio': asyncio, 'main': main})
            with self.assertRaises(RuntimeError):
                fr.active()
        self.assertEqual(seen, ['Николай: message', 'Николай: new agreement'])
        with service.service() as reopened:
            self.assertEqual(reopened.db.execute('SELECT count(*) FROM ev').fetchone()[0], 3)

    def test_unenrolled_writer_and_marker_loss(self):
        self._msg(1, 'legacy')
        service.maintain('enable')
        with self.assertRaises(RuntimeError):
            self._msg(2, 'must not reach day')
        with service.service() as active:
            self.assertEqual(active.db.execute('SELECT count(*) FROM ev').fetchone()[0], 1)
        self.marker.unlink()
        with self.assertRaisesRegex(RuntimeError, 'missing forks.mode'), service.service():
            self.fail('no legacy after loss')

    def test_projection_loss_is_not_an_implicit_downgrade_or_automatic_rebuild(self):
        self._msg(1, 'original')
        service.maintain('enable')
        with service.service():
            self._edit(1, 'replacement')
        self.db.rename(self.db.with_suffix('.saved'))
        with self.assertRaises(RuntimeError), service.service():
            self.fail('no automatic import at service entry')
        with self.assertRaises(RuntimeError):
            ml.hot_records(ROOM)
        service.maintain('rebuild')
        with service.service():
            self.assertEqual([r['line'] for r in ml.hot_records(ROOM)], ['Николай: replacement'])

    def test_independent_store_lease_prevents_rollback(self):
        self._msg(1, 'original')
        service.maintain('enable')
        with fr.Store(), self.assertRaises(BlockingIOError):
            service.maintain('rollback')
        self.assertEqual(self.marker.read_bytes(), b'active\n')

    def test_no_rollback_over_an_archive_only_revision(self):
        self._msg(1, 'old')
        service.maintain('enable')
        with service.service():
            gc.observe_message(peer_id=ROOM, topic_id=None, message_id=1, sender_id=2,
                               sender_name='Николай', reply_to_message_id=None,
                               timestamp=1, edited_at=100, text='new', origin='live')
        with self.assertRaisesRegex(RuntimeError, 'archive revisions'):
            service.maintain('rollback')
        self.assertEqual(self.marker.read_bytes(), b'active\n')
        with service.service():
            raw = json.loads(gc.archive_path(ROOM).read_bytes())
            source, direction, line = gc.epoch_life_signature(raw)
            ml.record_message(ROOM, line, actor='Николай', direction=direction,
                              source_id=source, ts=100)
        slug = gc.archive_path(ROOM).parent.name
        old_projection = self._file('.state/group_context/' + slug + '.json', {'cached': True})
        old_map = self._file('groups/' + slug + '/MAP.md', 'generated')
        backfill = self._file('.state/group_context/' + slug + '.backfill.json', {'cursor': 1})
        service.maintain('rollback')
        self.assertFalse(old_projection.exists())
        self.assertFalse(old_map.exists())
        self.assertEqual(json.loads(backfill.read_bytes()), {'cursor': 1})
        self.assertEqual(ml.hot_records(ROOM)[0]['line'], line)

    def test_verified_frontier_is_restored_even_when_legacy_cursor_was_dirty(self):
        rows = [self._msg(1, 'old'), self._msg(2, 'remaining covered')]
        self._compact(rows)
        service.maintain('enable')
        with service.service():
            updated = self._edit(1, 'latest')
        service.maintain('rollback')
        state = ml._load_state(ROOM)
        self.assertEqual(state['frontier'], [])
        self.assertEqual([r['id'] for r in state['hot']], [updated['id']])

    def test_wakes_must_drain_and_interrupted_rollback_stays_closed(self):
        self._msg(1, 'old')
        service.maintain('enable')
        wake = self._file('.state/group_wakes.json', {'schema': 'praxis.group-wakes.v1',
                                                      'current': {ROOM: {}}, 'waiting': {}})
        with self.assertRaisesRegex(RuntimeError, 'drain'):
            service.maintain('rollback')
        self.assertEqual(self.marker.read_bytes(), b'active\n')
        wake.unlink()
        with patch.object(ml, '_save_state', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                service.maintain('rollback')
        self.assertEqual(self.marker.read_bytes(), b'rollback\n')
        with self.assertRaises(RuntimeError), service.service():
            self.fail('partial rollback not serviceable')
        service.maintain('rollback')
        self.assertEqual(self.marker.read_bytes(), b'legacy\n')

    def test_rollback_refreshes_old_readers_then_old_writer_requires_verification(self):
        self._msg(1, 'first version')
        original = ml._load_state(ROOM)
        original['bootstrap_v1'] = True
        ml._save_state(original)
        mirror = self._file('.buffers/' + ROOM + '.json', ['Николай: first version'])
        old_epoch = self._file('.state/epoch/' + ROOM + '.json',
                               {'n': 3, 'pending': 'requested', 'blocks': ['old'],
                                'tape': {'n': 4, 'cursor': {'offset': 7}}})
        other_state = self._file('.state/life/formation.request.json', {'proposal': 7})
        service.maintain('enable')
        with service.service():
            edited = self._edit(1, 'current agreement')
            self._msg(2, 'new room', chat=OTHER)
            new_mirror = self._file('.buffers/' + OTHER + '.json', ['stale'])
            count = len(ml.iter_events())
        done = service.maintain('rollback')
        self.assertTrue(done['verify_on_return'])
        self.assertEqual(done['cursors'], 2)
        self.assertEqual(json.loads(other_state.read_bytes()), {'proposal': 7})
        self.assertEqual(json.loads(old_epoch.read_bytes()), {'n': 4, 'pending': 'requested'})
        old_path = self.state / done['backup'] / old_epoch.relative_to(ml.MEM_DIR)
        self.assertEqual(json.loads(old_path.read_bytes())['blocks'], ['old'])
        self.assertEqual(json.loads(mirror.read_bytes()), ['Николай: current agreement'])
        self.assertEqual(json.loads(new_mirror.read_bytes()), ['Николай: new room'])
        self.assertEqual([r['id'] for r in ml._load_state(ROOM)['hot']], [edited['id']])
        with service.service() as legacy:
            self.assertIsNone(legacy)
            self.assertTrue(ml.bootstrap_legacy(OTHER, json.loads(new_mirror.read_bytes()))['already'])
            self.assertEqual(len(ml.iter_events()), count)
            self._msg(3, 'post rollback')
        with self.assertRaises(RuntimeError):
            service.maintain('enable')
        self.assertEqual(self.marker.read_bytes(), b'legacy\n')
        service.maintain('rebuild')
        self.assertEqual(service.maintain('verify')['mode'], 'active')
        with service.service():
            self.assertIn('Николай: post rollback', [r['line'] for r in ml.hot_records(ROOM)])

    def test_panel_and_identity_use_independent_point_indexes(self):
        import brain, panel
        for n in range(6):
            ml.append_event('brain_switch', text=str(n), ts=float(n+1))
        service.maintain('enable')
        with service.service() as store, patch.object(brain, 'catalog', return_value={}):
            ml.append_event('identity_note', text='personal', ts=10.)
            ml.append_event('brain_switch', text='latest', ts=12.)
            with patch.object(ml, 'iter_events', side_effect=AssertionError):
                self.assertEqual([r['text'] for r in panel.brain_catalog()['switches']],
                                 ['latest','5','4','3','2'])
                self.assertEqual([r['text'] for r in store.recent_shifts(5)], ['personal'])

    def test_first_legacy_write_also_excludes_cutover(self):
        with fr.legacy_write(ml.MEM_DIR), self.assertRaisesRegex(RuntimeError, 'in progress'):
            service.maintain('enable')
        self.assertFalse(self.db.exists())

    def test_rebuild_cannot_reclassify_covered_branch_after_damage(self):
        a, b = self._msg(1, 'before'), self._msg(2, 'after')
        item = self._compact([a,b])
        path = self.tmp / item['path']
        raw = path.read_bytes()
        service.maintain('enable')
        changed = dict(item, first_ts=b['ts'], last_ts=a['ts'])
        path.write_bytes(('<!-- praxis-compact: ' + json.dumps(changed) + ' -->\n').encode()
                         + raw.partition(b'\n')[2])
        with self.assertRaisesRegex(RuntimeError, 'archive-only'):
            service.maintain('rebuild')
        with self.assertRaises(RuntimeError), service.service():
            self.fail('broken fold silently retired')
        path.write_bytes(raw)
        self.assertEqual(service.maintain('rebuild')['archive_only'], 0)
        with service.service():
            self.assertFalse(ml.hot_records(ROOM))

    def test_equal_observation_order_uses_journal_not_random_id(self):
        from test_forks_events import event, GROUP
        import forks_rehearse
        from collections import Counter
        ml.EVENTS_DIR.mkdir(parents=True,exist_ok=True)
        rows = [event(2,'1:edit:x'),event(1,'1:edit:y')]
        (ml.EVENTS_DIR/'2026-12-26.jsonl').write_bytes(b''.join((json.dumps(r)+'\n').encode() for r in rows))
        counts, errors = Counter(), Counter()
        forks_rehearse._inventory(ml.MEM_DIR, counts)
        cuts = forks_rehearse._legacy_cut(ml.MEM_DIR, counts)
        self.assertEqual(counts['legacy_revision_places'],1)
        for action in ('enable', 'rebuild'):
            with self.assertRaises(service.IncompatibleCut) as cm:
                service.maintain(action)
            self.assertEqual(cm.exception.counts, {'legacy_only_ids': 1, 'canonical_only_ids': 1})
            self.assertEqual(service._mode(ml.MEM_DIR), 'off')
        # Inspect the candidate without publishing it. Downgrade still refuses
        # the same data independently of the new preflight.
        with fr.Store(exclusive=True) as store:
            with self.assertRaisesRegex(RuntimeError,'current revisions'):
                service._legacy(ml.MEM_DIR, store, self.state / 'epoch')
            with fr.activate(store):
                self.assertEqual(ml.hot_records(GROUP)[0]['id'], rows[-1]['id'])
                self.assertEqual(forks_rehearse._digest(ml.hot_records(GROUP)), cuts[GROUP]['hot'])

    def test_pending_before_enable_stays_off_and_reports_only_counts(self):
        from collections import Counter
        import forks_rehearse
        self._msg(1, 'original')
        for mid in (1,2):
            gc.observe_message(peer_id=ROOM, topic_id=None, message_id=mid, sender_id=2,
                               sender_name='Николай', reply_to_message_id=None,
                               timestamp=1, edited_at=100, text='private-new', origin='live')
        counts = Counter()
        with self.assertRaises(service.IncompatibleCut) as cm:
            forks_rehearse._cycle(ml.MEM_DIR, counts, Counter())
        self.assertEqual(cm.exception.counts, {'pending_revisions': 2, 'pending_newer': 1,
                                               'pending_without_winner': 1})
        self.assertEqual(counts['preflight_pending_revisions'], 2)
        self.assertFalse(self.marker.exists())
        self.assertFalse((self.state / 'forks.epoch').exists())
        self.assertEqual(service._mode(ml.MEM_DIR), 'off')
        self.assertEqual(len(ml.iter_events()), 1)
        with self.assertRaises(service.IncompatibleCut):
            service.maintain('rebuild')
        self.assertEqual(service._mode(ml.MEM_DIR), 'off')

    def test_fully_covered_cross_topic_conflict_cannot_downgrade(self):
        self._compact([self._msg(1,'old')])
        service.maintain('enable')
        with service.service():
            self._edit(1,'new',chat=ROOM+'__topic__11')
            self.assertFalse(ml.hot_records(ROOM))
        with self.assertRaisesRegex(RuntimeError,'current revisions'):
            service.maintain('rollback')
        self.assertEqual(self.marker.read_bytes(), b'active\n')
