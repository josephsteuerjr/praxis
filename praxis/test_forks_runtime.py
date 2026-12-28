"""Boundary tests, not just microbenchmarks. All sources are temporary."""
import json
import os
import unittest
from unittest.mock import patch

import memory_life as ml
import forks_runtime as fr
import test_group_compact_roundtrip as flow
from test_coverage_vs_current import Base, ROOM


def view(store):
    return store.snapshot(ROOM, peer_id=ROOM, topic_id=None, whole_room=False, members=None,
                          occurrences=[], summary_max_chars=7000)[0]


@unittest.skipUnless(os.name == 'posix', 'offline POSIX experiment')
class Runtime(Base):
    def test_bad_directory_is_not_an_empty_import(self):
        ml.EVENTS_DIR.parent.mkdir(parents=True, exist_ok=True)
        ml.EVENTS_DIR.touch()
        with fr.Store() as store, self.assertRaises(NotADirectoryError):
            store.import_room(ROOM)

    def test_bad_state(self):
        ml.STATE_DIR.mkdir(parents=True, exist_ok=True)
        ml._state_path(ROOM).write_bytes(b'{')
        with fr.Store() as store, self.assertRaises(ValueError):
            store.import_room(ROOM)

    def test_unsupported_edit_does_not_poison_day_or_tail(self):
        with fr.Store() as store:
            store.import_room(ROOM)
            with fr.activate(store):
                edits = [(line, dict(source_id=f'{i}:edit:1', actor='X', ts=float(i)))
                         for i, line in enumerate(['yes', ' ', 'also'], 1)]
                self.assertEqual(ml.record_edit_batch(ROOM, edits), [True, False, True])
        with fr.Store() as store:
            self.assertEqual([r['line'] for r in view(store)['hot']], ['yes', 'also'])
            self.assertEqual(len(ml.iter_events(chat_id=ROOM)), 2)

    def test_hot_reader_and_exit(self):
        self._msg(1, 'old')
        with fr.Store() as store:
            store.import_room(ROOM)
            with fr.activate(store):
                updated = self._edit(1, 'replacement')
                self.assertEqual([r['id'] for r in ml.hot_records(ROOM)], [updated['id']])
        self.assertEqual([r['id'] for r in ml.hot_records(ROOM)], [updated['id']])

    def test_after_link_failure_is_not_an_unpublished_fold(self):
        self._msg(1, 'old')
        self._msg(2, 'new')
        with fr.Store() as store:
            store.import_room(ROOM)
            with fr.activate(store):
                draft = ml.group_compact_prepare(ROOM, 1, 2)
                with patch.object(fr, '_sync', side_effect=OSError('simulated')):
                    result = ml.group_compact_write(ROOM, draft['snapshot'], 'New recollection.')
                self.assertTrue(result['linked'])
                self.assertTrue((ml.BASE/result['path']).is_file())
                self.assertNotIn('folded', result)
                with self.assertRaises(RuntimeError):
                    view(store)
        self.assertEqual(ml.rebuild_state(ROOM)['hot'], [])

    def test_global_shifts_without_day_scan(self):
        import identity
        for t in (300, 100, 200):
            ml.append_event('identity_note', ts=t, text=f'note {t}')
        ml.append_event('identity_shift', chat_id=ROOM, ts=500, text='not global')
        with fr.Store() as store:
            store.import_room(ROOM)
            with fr.activate(store):
                ml.append_event('identity_shift', ts=250, text='late')
                with patch.object(ml, '_event_paths', side_effect=AssertionError('scan')):
                    rows = identity.recent_shifts(2)
                self.assertEqual([r['text'] for r in rows], ['late', 'note 300'])
            self.assertEqual(rows, identity.recent_shifts(2))

    def test_import_edit_restart_compare_originals(self):
        rows = [self._msg(i, 'original ' + str(i)) for i in range(1, 101)]
        self._compact(rows, summary='then we believed it')
        self._msg(101, 'question')
        with fr.Store() as store:
            store.import_room(ROOM)
            with fr.activate(store):
                self._edit(50, 'new text')
                self.assertEqual(self._msg(50, 'duplicate')['id'], rows[49]['id'])
                self._delete(101)
                now = view(store)
                self.assertEqual(len(now['hot']), 2)
                self.assertNotIn('then we believed it', now['summary'])
        with fr.Store() as other:
            self.assertEqual(now, view(other))
        baseline = ml.epoch_snapshot(ROOM, tape_peer=ROOM)
        import forks_folds
        coverage = ml._both_graphs(ROOM)[1]
        self.assertEqual(now['boundary'], forks_folds.reference_boundary(ROOM,[ROOM],coverage))
        for k in ('hot', 'summary'):
            self.assertEqual(now[k], baseline[k])

    def test_interrupted_append_read_only_replay(self):
        with fr.Store() as store:
            store.import_room(ROOM)
            with fr.activate(store), patch.object(store, '_project', side_effect=OSError('simulated')):
                with self.assertRaises(OSError):
                    self._msg(10, 'once')
                with self.assertRaises(RuntimeError):
                    view(store)
        with fr.Store() as recovered, fr.activate(recovered):
            seen = view(recovered)['hot']
            self.assertEqual(len(seen), 1)
            self.assertEqual(self._msg(10, 'once')['id'], seen[0]['id'])
            self.assertEqual(len(ml.iter_events(chat_id=ROOM)), 1)

    def test_abort_before_append(self):
        with fr.Store() as store:
            store.import_room(ROOM)
            with fr.activate(store), patch.object(ml, '_write_day', side_effect=OSError('simulated')):
                with self.assertRaises(OSError):
                    self._msg(10, 'absent')
        with fr.Store() as recovered:
            self.assertFalse(view(recovered)['hot'])

    def test_missing_row_and_new_import(self):
        self._msg(10, 'old')
        edit = self._edit(10, 'correction')
        with fr.Store() as store:
            store.import_room(ROOM)
            store.db.execute('DELETE FROM ev WHERE id=?', (edit['id'],))
            with self.assertRaises(RuntimeError):
                view(store)
        store.path.rename(store.path.with_suffix('.broken'))
        with fr.Store() as rebuilt:
            rebuilt.import_room(ROOM)
            self.assertEqual([r['id'] for r in view(rebuilt)['hot']], [edit['id']])

    def test_missing_state_original(self):
        self._msg(10, 'once')
        state = ml._load_state(ROOM)
        state['hot'][0]['line'] = 'only in cursor'
        ml._save_state(state)
        with fr.Store() as store, self.assertRaises(ValueError):
            store.import_room(ROOM)

    def test_invalid_day(self):
        self._msg(1, 'one')
        path, = ml.EVENTS_DIR.glob('*.jsonl')
        path.write_bytes(path.read_bytes() + b'{')
        with fr.Store() as store, self.assertRaises(ValueError):
            store.import_room(ROOM)


@unittest.skipUnless(os.name == 'posix', 'offline POSIX experiment')
class Conversation(Base):
    def test_full_turn_with_compact(self):
        test = flow.OrdinaryGroupCompact('test_current_group_without_pointers')
        with test.subTest():
            test.setUp()
            try:
                initial = test._compact
                def first(rows, **kwargs):
                    prior = initial(rows, **kwargs)
                    store = self.enterContext(fr.Store())
                    store.import_room(ROOM)
                    self.enterContext(fr.activate(store))
                    return prior
                test._compact = first
                import forks_events
                with patch.object(forks_events, 'hot', wraps=forks_events.hot) as hot:
                    test.test_current_group_without_pointers()
                    self.assertGreaterEqual(hot.call_count, 3)
            finally:
                self.doCleanups()
                test.tearDown()
                test.doCleanups()

    def test_search_loss_at_model_boundary(self):
        from forks_recall import Recall
        case = flow.OrdinaryGroupCompact()
        case.setUp()
        try:
            a = case._msg(1, 'Mail принят')
            b = case._msg(2, 'Нет, только подготовлен')
            c = case._msg(3, 'Решили отложить')
            case._compact([a, b, c], summary='Вчера обсуждали проект.')
            case._msg(4, 'добрый день')
            ml.record_message(ROOM, 'Praxis: привет', actor='Praxis', direction='out',
                              source_id='5', ts=5., is_dm=False)
            seen = []
            def provider(role, *, messages, **kwargs):
                seen.append(str((messages, kwargs.get('system'))))
                return flow.agent.llm.LLMResponse(stop_reason='tool_use', blocks=[dict(
                    type='tool_use', id='stop', name='end_turn', input={'outcome':'done'})])
            with Recall() as r, fr.Store(recall=r, hint_budget=2400) as store:
                store.import_room(ROOM)
                store.select(ROOM, [(a['id'], []), (b['id'], [('objection', a['id'])]),
                                    (c['id'], [('outcome', b['id'])])])
                self.assertTrue(r.delete('life:' + b['id'], visibility='room:' + ROOM))
                self.assertTrue(r.delete('life:' + a['id'], visibility='room:' + ROOM))
                self.assertFalse(r.search('Mail', visibility='room:' + ROOM))
                from forks_recall import Episode
                r.put(Episode('private-copy', '1', 'Mail PRIVATEMARK', 'desk'))
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(1) as pool:
                    self.assertIn(b['id'], pool.submit(store.hints, ROOM, 'Mail').result())
                store.hint_budget = 110
                self.assertIn('пропуски', store.hints(ROOM, 'Mail'))
                store.hint_budget = 2400
                with fr.activate(store), patch.object(flow.agent.llm, 'chat', provider):
                    for mid in (6, 7):
                        case._msg(mid, 'Mail?')
                        case.turn(mid, 'Mail?')
                        store.hint_budget = 0
                    store.hint_budget = 2400
                    case._edit(2, 'уточнили')
                    self.assertEqual(store.hints(ROOM, 'Mail'), '')
            self.assertEqual(len(seen), 2)
            self.assertNotIn('PRIVATEMARK', str(seen))
            for text in ('Архивная выборка', 'только подготовлен', 'Решили отложить', b['id']):
                self.assertIn(text, seen[0])
                self.assertNotIn(text, seen[1])
        finally:
            case.tearDown()
            case.doCleanups()
