"""Private synthetic fixtures. A stale hit isn't permission; a miss isn't absence."""
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

import forks_activity as catalog
import forks_activity_facts as facts
import forks_activity_worker as background
import test_activity_navigation as nav


@unittest.skipUnless(os.name == 'posix', 'Linux activity index')
class Cut(unittest.TestCase):
    def setUp(self):
        x = self.x = nav.ActivityNavigation()
        self.addCleanup(x.doCleanups)
        x.setUp()
        self.m = x.m
        self.root = x.base / 'memory'
        self.grant = catalog.permission(self.root, '42')

    def test_reconciliation_per_journal_not_by_call_id_alone(self):
        m, x = self.m, self.x
        for rid in ('a', 'other'):
            x.cli.start(rid)
            m.start_tool(rid, 'same', 'write', {}, side_effect=True)
            m.store_result(rid, 'unknown', call_id='same', name='write-uncertain-error', event_kind='tool_uncertain_error')
            m.transition(rid, 'in_doubt')
        x.cli.start('b')
        args = dict(run_id=' a ', call_id=' same ', outcome=' NOT_APPLIED ', evidence='verified via fixture')
        m.start_tool('b', 'one', 'reconcile_run', args, side_effect=True)
        for rid in ('a', 'other'):
            m.resolve_in_doubt(rid, 'same', 'not_applied', evidence={'fixture': True}, actor='praxis:self', reason='checked')
            m.resume(rid, actor='praxis:self')
            m.transition(rid, 'done')
        m.store_result('b', 'closed', name='reconcile_run', call_id='one')
        m.start_tool('b', 'bad', 'reconcile_run', dict(args, outcome=['failed']), side_effect=True)
        m.store_result('b', 'invalid', name='reconcile_run', call_id='bad')
        m.transition('b', 'done')
        catalog.refresh(x.base, '42')
        hit, = x.page('filter', query='tool:reconcile_run')['results']
        start, _, bad, _ = x.page('trace', **nav.ref(hit))['results']
        self.assertNotIn('related', bad)
        related = start['related']
        self.assertEqual((related['run_id'], related['outcome']), ('a', 'not_applied'))
        steps = x.page('trace', **nav.ref(related))['results']
        self.assertEqual([s.get('outcome') for s in steps], [None, 'in_doubt', 'not_applied'])
        self.assertEqual(steps[-1]['seq'], related['seq'])
        m.append_event('a', 'observation', projection='desk')
        self.assertNotIn('related', x.page('trace', **nav.ref(hit))['results'][0])
        self.assertFalse(nav.lookup('trace', **nav.ref(related))['ok'])

    def test_unique_match_beyond_64_same_clock_and_independent_body_authorization(self):
        x = self.x
        with patch('run_manager._utc_now', return_value='2026-01-02T03:04:05.000Z'):
            x.publish('a-first', 'failed', 'ok')
            for i in range(65):
                x.publish(f'later{i}', 'ok')
            x.publish('unreadable', 'ok')
        (self.m.path('unreadable') / 'events.jsonl').unlink()
        w = background._Worker(self.root, '42', self.grant)
        w.sweep()
        self.assertEqual(len(catalog.indexed_ids(self.root, '42')), 66)
        with patch.object(facts, 'load', wraps=facts.load) as loads:
            hit, = x.page('filter', query=nav.QUERY)['results']
            self.assertEqual([c.args[2] for c in loads.call_args_list], ['a-first'])
        self.assertEqual(hit['run_id'], 'a-first')
        self.assertEqual([s['run_id'] for s in x.pages('browse', limit=10)][-1], 'a-first')
        self.assertTrue(x.page('status')['coverage']['partial'])
        db_path, = (self.root/'.state').glob('forks-activity-*.d/*.sqlite3')
        for value in (nav.BODY, 'private-argument', 'private-target', 'private-model-call', 'private goal'):
            self.assertNotIn(value.encode(), db_path.read_bytes())
        def reviewed():
            return nav.nav.lookup(corpus='runs', action='filter', query='run:a-first')['results']
        self.assertEqual(reviewed(), [])
        source, _ = x.cli.inventory('--run', 'a-first')
        x.cli.approve(source)
        approved, = reviewed()
        self.assertEqual(approved['seq'], hit['matched_seq'])
        self.assertEqual(nav.v1.runs(approved, 'open')['results'][0]['text'], nav.BODY)
        x.cli.invoke('revoke', source['address'])
        self.assertFalse(nav.v1.runs(approved, 'open')['ok'])
        self.assertEqual(reviewed(), [])
        self.assertEqual(x.page('filter', query=nav.QUERY)['results'], [hit])

    def test_reviewed_join_rechecks_context_but_open_stays_independent(self):
        from test_activity_scope import ActivityScope
        from run_context import RunContext
        import forks_activity_read as reader
        ctx = RunContext.create(run_id='self', kind='task_window', goal='fixture',
                                principal_id='praxis:self', scope='owner')
        self.m.create(ctx, ActivityScope().document())
        self.m.transition('self', 'running')
        self.x.cli.tool('self', 'inspect', 'approved')
        self.m.transition('self', 'done')
        source, = self.x.cli.inventory('--run', 'self')
        self.x.cli.approve(source)
        catalog.refresh(self.x.base, '42')
        self.x.access('off')
        self.assertTrue(nav.v1.runs(source, 'trace')['results'])
        path = self.m.path('self') / 'context.md'
        verify = reader._verified
        def change(*a, **kw):
            result = verify(*a, **kw)
            path.unlink()
            return result
        with patch.object(reader, '_verified', change):
            self.assertFalse(nav.v1.runs(source, 'trace')['ok'])
        self.assertFalse(nav.v1.runs(source, 'trace')['ok'])
        self.assertEqual(nav.v1.runs(source, 'open')['results'][0]['text'], 'approved')

    def test_linked_list_settlement_is_unknown_not_an_absent_receipt(self):
        from test_continuity_interrupted_source import OperatorReadRecovery
        case = OperatorReadRecovery()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.apply()
        steps = facts.load(case.base, '42', case.rid)[1]['steps']
        start, = [s for s in steps if s.get('call_id') == case.child and s['kind'] == 'tool_started']
        result, = [s for s in steps if s.get('start_seq') == start['seq']]
        self.assertEqual((result['kind'], result['outcome']), ('resolve_linked_read', 'unknown'))

    def test_hard_exit_mid_transaction_then_restart(self):
        x = self.x
        x.publish('first', 'ok')
        catalog.refresh(x.base, '42', ['first'])
        for rid in ('new1', 'new2'):
            x.publish(rid, 'failed')
        # Kill only the new process itself, after its first INSERT but before commit.
        trial = '''import os,sys,pathlib
import forks_activity as c
base=pathlib.Path(sys.argv[1])
g=c.permission(base/'memory','42')
c.mark(base/'memory','42',g,'scanning')
put=c._replace
def stop(db,row):
    put(db,row)
    os._exit(73)
c._replace=stop
c.refresh(base,'42',['new1','new2'],generation=g)
'''
        self.assertEqual(subprocess.run([sys.executable, '-B', '-c', trial, str(x.base)], timeout=20).returncode, 73)
        self.assertEqual([s['run_id'] for s in x.page('browse')['results']], ['first'])
        cut = x.page('status')['coverage']
        self.assertEqual(cut['newest']['run_id'], 'first')
        self.assertTrue(cut['partial'])
        for _ in range(2):
            background._Worker(self.root, '42', self.grant).sweep()
            self.assertCountEqual([s['run_id'] for s in x.page('browse')['results']], ['first', 'new1', 'new2'])
            self.assertCountEqual([s['run_id'] for s in x.page('filter', query=nav.QUERY)['results']], ['new1','new2'])
            with catalog._index(self.root, '42') as db:
                self.assertEqual(db.execute('SELECT count(*) FROM step').fetchone()[0], 12)
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchall(), [('ok',)])

    def test_revoke_mid_batch_no_commit_no_stale_link_on_regrant(self):
        x = self.x
        x.publish('first', 'ok')
        catalog.refresh(x.base, '42', ['first'])
        hit, = x.page('browse')['results']
        x.publish('second', 'failed')
        put = catalog._replace
        def revoke(db, row):
            put(db, row)
            x.access('off')
        with patch.object(catalog, '_replace', revoke), self.assertRaises(ValueError):
            catalog.refresh(x.base, '42', ['second'], generation=self.grant)
        self.assertEqual(catalog.indexed_ids(self.root, '42'), {'first'})
        x.access('on')
        self.assertFalse(nav.lookup('trace', **nav.ref(hit))['ok'])
        current, = x.page('browse')['results']
        self.assertNotEqual(nav.ref(hit), nav.ref(current))
        self.assertTrue(x.page('trace', **nav.ref(current))['results'])

    def test_worker_to_private_pointer_dispatch_without_a_manual_build(self):
        import io
        import json
        import threading
        from contextlib import redirect_stdout
        import agent
        import forks_runtime
        ready = threading.Event()
        store = forks_runtime.active()
        put = catalog.refresh
        def watch(base, owner, ids, **kw):
            result = put(base, owner, ids, **kw)
            if 'automatic' in ids and result['updated']:
                ready.set()
            return result
        with patch.object(catalog, 'refresh', watch), patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='on'):
            background.start(store)
            self.x.publish('automatic', 'failed', 'ok')
            self.assertTrue(ready.wait(8))
            tool = json.loads(agent.tool_describe('memory_navigate'))
            self.assertIn('activity', tool['input_schema']['properties']['corpus']['enum'])
            args = dict(corpus='activity', action='filter', query=nav.QUERY)
            block, ok, reason = agent._unwrap_dispatch(dict(name='call', input=dict(
                name='memory_navigate', args_json=json.dumps(args))))
            self.assertTrue(ok, reason)
            hit, = json.loads(agent.TOOL_IMPL[block['name']](**block['input']))['results']
            self.assertEqual(hit['run_id'], 'automatic')
            with redirect_stdout(io.StringIO()) as buf:
                self.assertEqual(catalog.main(['--base', str(self.x.base), '--owner-id', '42', '--status']), 0)
            self.assertTrue(json.loads(buf.getvalue())['enabled'])
            self.x.access('off')
            self.assertFalse(nav.lookup('trace', **nav.ref(hit))['ok'])

    def test_duplicate_after_load_rejects_even_a_lookahead_row(self):
        import shutil
        x = self.x
        x.publish('one', 'ok')
        x.publish('two', 'ok')
        catalog.refresh(x.base, '42')
        baseline = x.page('browse', limit=1)
        self.assertEqual(baseline['next_offset'], 1)
        load = facts.load
        for rid in ('one', 'two'):
            source = self.m.path(rid)
            duplicate = self.m.root / '1900-01' / rid
            def duplicate_after(*args, **kw):
                result = load(*args, **kw)
                if args[2] == rid:
                    shutil.copytree(source, duplicate)
                return result
            with patch.object(facts, 'load', duplicate_after):
                response = nav.lookup('browse', limit=1)
                self.assertFalse(response['ok'])
                self.assertNotIn('next_offset', response)
            shutil.rmtree(duplicate)
            self.assertEqual(x.page('browse', limit=1), baseline)

    def test_context_read_retries_without_change_and_no_disagreement_with_cli(self):
        import forks_runs
        from test_activity_scope import ActivityScope
        from run_context import RunContext
        for rid, doc in [('self', ActivityScope().document()), ('old', 'legacy authority missing')]:
            self.m.create(RunContext.create(run_id=rid, kind='task_window', goal='fixture',
                                           principal_id='praxis:self', scope='owner'), doc)
            self.m.transition(rid, 'running')
            self.m.transition(rid, 'done')
        w = background._Worker(self.root, '42', self.grant)
        read = forks_runs.read_evidence_bytes
        def fail(path, **kw):
            if path.name == 'context.md' and path.parent.name == 'self':
                raise OSError(5, 'synthetic read error')
            return read(path, **kw)
        with patch.object(forks_runs, 'read_evidence_bytes', fail):
            w.sweep()
            self.assertTrue(w.retry)
            self.assertEqual(catalog.indexed_ids(self.root, '42'), set())
        for refresh in (w.sweep, lambda: catalog.refresh(self.x.base, '42'), w.sweep,
                        background._Worker(self.root, '42', self.grant).sweep):
            refresh()
            self.assertEqual(catalog.indexed_ids(self.root, '42'), {'self'})
            self.assertEqual(self.x.page('browse')['results'][0]['run_id'], 'self')
