"""Physical child views: actual worker wire, scoped evidence, paging and linked receipts."""
import hashlib
import json
import unittest
from unittest import mock

import forge
import forge_runtime
import forge_worker
import test_forge_mesh_worker_2612 as workers
import test_work_receipts_1612 as linked
import work_receipts


DIVIDER = '\n--- worker log ---\n'


class DelegateViews(unittest.TestCase):
    unit = workers.MeshWorker.unit
    run_scripted = workers.MeshWorker.run_scripted

    def setUp(self):
        workers.MeshWorker.setUp(self)
        self.enterContext(forge.frame_language.use("en"))
        context = forge._ordinary_worker_context(self.task, self.root, [], None)
        parent, request = self.unit(role='scout', max_iters=5, worker_context=context)
        self.path = parent / 'request.json'
        self.request = dict(request, _verified_request_path=str(self.path.resolve()))
        self.child, _ = self.unit('agent-12345678', role='reviewer', parent_unit_id=parent.name)
        self.target = self.child / 'result.json'
        self.answer = 'Финал: a\r\nb 🙂 — checked.'
        self.sha = linked.save(self.target, dict(status='done', complete=True, result=self.answer,
                                                trace=[dict(output='\\"' * 31000)], tool_calls=1))
        (self.child / 'supervisor.log').write_bytes(b'log\n' * 5000)
        probe = mock.patch.object(forge, '_writer_ended', return_value=True)
        probe.start()
        self.addCleanup(probe.stop)

    def dispatch(self, action, **args):
        return forge_worker._dispatch(self.request, 'delegate', dict(action=action, **args))

    def wait_call(self):
        return workers.model_tools(('delegate', dict(action='wait', agent_id=self.child.name)))

    def assert_preview(self, text):
        self.assertLessEqual(len(text), 12000)
        view = json.loads(text)
        self.assertEqual((view['agent_id'], view['result_sha256']), (self.child.name, self.sha))
        self.assertTrue(view['view_truncated'])
        self.assertIn('action=payload', view['detail'])
        self.assertIn('next_offset', view['detail'])
        self.assertNotIn('trace', view['result'])
        self.assertEqual(view['result']['result'], self.answer)
        self.assertTrue(view['result']['complete'])
        return view

    def test_wait_keeps_bounded_answer_on_wire_and_in_parent_trace(self):
        self.assertEqual(self.run_scripted(self.path, self.wait_call(), workers.finished), 0)
        _, second = self.seen
        text = second['messages'][-1]['content'][0]['content']
        view = self.assert_preview(text)
        self.assertEqual(view['status'], 'settled')
        parent = forge._read_json(self.path.parent / 'result.json')
        self.assertEqual(parent['trace'][0]['output'], text)
        self.assertEqual(forge._read_json(self.path.parent / 'handoff.json')['result_sha256'], self.sha)
        self.assertNotIn('full terminal result', next(t['description'] for t in second['tools'] if t['name'] == 'delegate'))
        self.assertIn('hash-bound preview', second['system'])

    def test_wait_counts_escapes_and_preserves_legacy_full_answer(self):
        answer = '\x01' * 3000
        sha = linked.change(self.target, result=answer)
        text = self.dispatch('wait', agent_id=self.child.name)
        self.assertLessEqual(len(text), 12000)
        view = json.loads(text)
        self.assertTrue(view['view_truncated'])
        self.assertNotIn('result', view['result'])
        self.assertEqual(view['result']['result_chars'], len(answer))
        self.assertEqual(view['result_sha256'], sha)
        request = forge._read_json(self.path)
        request['worker_context'].pop('delegate_pages')
        forge._atomic_json(self.path, request)
        legacy = json.loads(self.dispatch('wait', agent_id=self.child.name))
        self.assertEqual(legacy['result'], json.loads(self.target.read_bytes()))
        self.assertNotIn('view_truncated', legacy)

    def resume_wait(self):
        with mock.patch.object(forge, '_agent_capacity', return_value=''), \
             mock.patch.object(forge, '_launch_agent_unlocked', return_value=123), forge._mutation_lock(self.tid) as beat:
            self.assertEqual(forge._resume_child_wait(self.tid, self.path.parent, forge._read_json(self.path), beat), 123)
        receipt = forge._read_json(self.path.parent / 'resume.json')
        self.assertEqual(receipt['child_result_sha256'], self.sha)
        with mock.patch.object(forge_runtime, 'owns_wait_launch', return_value=True), \
             mock.patch.object(forge_worker, '_dispatch', side_effect=AssertionError('wait redispatched')):
            self.assertEqual(self.run_scripted(self.path, workers.finished), 0)
        events = forge_runtime.read_events(self.path.parent)['events']
        self.assertEqual(sum(r['kind'] == 'tool_result' for r in events), 1)
        return self.seen[-1]['messages'][-1]['content'][0]['content']

    def test_cold_wait_reconstructs_same_preview_before_tool_result(self):
        expected = self.dispatch('wait', agent_id=self.child.name)
        with mock.patch.object(forge, '_durable_wait_eligible', return_value=True):
            with mock.patch.object(forge, '_child_wait_result', side_effect=workers.Interrupted), \
                 self.assertRaises(workers.Interrupted):
                self.run_scripted(self.path, self.wait_call())
            (self.child / 'supervisor.log').write_text('different log')
            recovered = self.resume_wait()
        self.assertEqual(recovered, expected)
        self.assert_preview(recovered)

    def test_terminal_scout_fences_queued_reviewer_without_stranding_parent(self):
        forge._save_task(dict(self.task, max_active_workers=1))
        linked.change(self.path, role='worker')
        linked.change(self.child / 'request.json', role='scout')
        self.sha = linked.change(self.target, status='stalled', complete=False)
        queued, _ = self.unit('agent-bbbbbbbb', role='reviewer', status='queued', parent_unit_id=self.child.name)
        original = (queued / 'request.json').read_bytes()
        with mock.patch.object(forge, 'tick_queued', side_effect=AssertionError('spin')):
            view = json.loads(self.dispatch('wait', agent_id=self.child.name))
        self.assertEqual((view['status'], view['observation'], view['blocked_descendant']),
                         ('blocked', 'nonterminal', queued.name))
        self.assertEqual((view['result']['status'], view['result_sha256']), ('stalled', self.sha))
        self.assertFalse(view['result']['complete'])
        self.assertEqual((queued / 'request.json').read_bytes(), original)
        self.assertFalse((queued / 'result.json').exists())
        self.assertEqual(forge._read_json(self.path.parent / 'handoff.json')['state'], 'returned')

    def test_cold_wait_reuses_logged_blocker_after_explicit_stop(self):
        queued, _ = self.unit('agent-bbbbbbbb', role='reviewer', status='queued', parent_unit_id=self.child.name)
        event = forge_runtime.Journal.event

        def interrupt(journal, kind, **fields):
            row = event(journal, kind, **fields)
            if kind == 'tool_result':
                raise workers.Interrupted
            return row

        with mock.patch.object(forge, '_durable_wait_eligible', return_value=True):
            with mock.patch.object(forge_runtime.Journal, 'event', interrupt), self.assertRaises(workers.Interrupted):
                self.run_scripted(self.path, self.wait_call())
            self.dispatch('stop', agent_id=queued.name)
            self.assertTrue(forge._read_json(queued / 'result.json')['never_started'])
            view = self.assert_preview(self.resume_wait())
        self.assertEqual((view['status'], view['blocked_descendant']), ('blocked', queued.name))

    def test_no_return_for_live_unknown_or_ambiguous_grandchild(self):
        linked.change(self.path, role='worker')
        linked.change(self.child / 'request.json', role='worker')
        descendant, _ = self.unit('agent-bbbbbbbb', role='worker', parent_unit_id=self.child.name,
                                  status='queued', supervisor_pid=123)
        with mock.patch.object(forge, '_pid_alive', return_value=True), \
             mock.patch.object(forge, 'tick_queued', side_effect=workers.Interrupted):
            for mode in ('queued', 'running', 'unknown'):
                with self.subTest(mode=mode):
                    if mode == 'unknown':
                        linked.save(descendant / 'stop.json', dict(state='unresolved'))
                    else:
                        linked.change(descendant / 'request.json', status=mode)
                    with self.assertRaises(workers.Interrupted):
                        self.dispatch('wait', agent_id=self.child.name)
                    self.assertEqual(forge._read_json(self.path.parent / 'handoff.json')['state'], 'waiting')

    def test_worker_wire_poll_payload_and_disposition(self):
        selected = dict(agent_id=self.child.name)
        calls = workers.model_tools(
            ('delegate', dict(action='poll', **selected)),
            ('delegate', dict(action='payload', kind='result', result_sha256=self.sha,
                              offset=0, limit=8000, list_sha256=None, **selected)),
            ('delegate', dict(action='disposition', result_sha256=self.sha, disposition='integrated', **selected)))
        self.assertEqual(self.run_scripted(self.path, calls, workers.finished), 0)
        first, second = self.seen
        delegate = next(t for t in first['tools'] if t['name'] == 'delegate')
        self.assertNotIn('mesh', {t['name'] for t in first['tools']})
        wire = forge_worker.llm.tools_to_openai([delegate])[0]['function']['parameters']
        self.assertIn('payload', wire['properties']['action']['enum'])
        for field in ('kind', 'result_sha256', 'offset', 'limit', 'list_sha256'):
            self.assertIn(field, wire['required'])
        poll, payload, receipt = [item['content'] for item in second['messages'][-1]['content']]
        view = json.loads(poll.partition(DIVIDER)[0])
        self.assertLessEqual(len(poll), 12000)
        self.assertTrue(view['view_truncated'])
        self.assertEqual((view['result'], view['complete'], view['result_sha256']), (self.answer, True, self.sha))
        self.assertNotIn('trace', view)
        self.assertIn('next_offset', view['detail'])
        self.assertEqual(json.loads(receipt)['result_sha256'], self.sha)
        self.assertEqual(json.loads(payload)['sha256'], self.sha)
        self.assertIsNotNone(json.loads(payload)['next_offset'])
        self.assertLessEqual(len(payload), 12000)

    def test_final_tail_page_is_not_proof_of_the_whole_answer(self):
        linked.change(self.path, max_iters=2)
        answer = 'not just the last page ' * 700
        sha = linked.change(self.target, result=answer)
        last = len(self.target.read_text(encoding='utf8')) - 10
        poll = workers.model_tools(('delegate', dict(action='poll', agent_id=self.child.name)))
        tail = workers.model_tools(('delegate', dict(action='payload', agent_id=self.child.name,
                                    result_sha256=sha, kind='result', offset=last)))
        self.assertEqual(self.run_scripted(self.path, poll, tail, workers.finished), 0)
        messages = self.seen[-1]['messages']
        self.assertIsNone(json.loads(messages[-2]['content'][0]['content'])['next_offset'])
        self.assertEqual(json.loads(messages[-1]['content'].splitlines()[-1])['result'], answer)

    def test_legacy_context_keeps_original_schema(self):
        raw = forge._read_json(self.path)
        raw['worker_context'].pop('delegate_pages')
        forge._atomic_json(self.path, raw)
        self.assertEqual(self.run_scripted(self.path, workers.finished), 0)
        offered = next(t for t in self.seen[0]['tools'] if t['name'] == 'delegate')
        self.assertEqual(offered, forge_worker.tool_language.apply([forge_worker.CONTEXT_DELEGATE_TOOL])[0])
        self.assertNotIn('payload', offered['input_schema']['properties']['action']['enum'])

    def test_old_parent_without_page_tool_retains_long_reply_and_original_roster(self):
        raw = forge._read_json(self.path)
        raw['worker_context'].pop('delegate_pages')
        forge._atomic_json(self.path, raw)
        for i in range(20):
            self.unit(f'agent-{i+100:08x}', parent_unit_id=raw['id'], brief='x' * 180)
        self.assertEqual(len(self.dispatch('list').splitlines()), 21)
        linked.save(self.target, dict(status='done', complete=True, result='a' * 13000))
        view = json.loads(self.dispatch('poll', agent_id=self.child.name).partition(DIVIDER)[0])
        self.assertEqual(view['result'], 'a' * 13000)

    def test_exact_unicode_record_pages_and_changed_or_missing_identity(self):
        wait = self.assert_preview(self.dispatch('wait', agent_id=self.child.name))
        params = dict(agent_id=wait['agent_id'], result_sha256=wait['result_sha256'])
        chunks = []
        cursor = 0
        while cursor is not None:
            output = self.dispatch('payload', offset=cursor, **params)
            self.assertLessEqual(len(output), 12000)
            page = json.loads(output)
            self.assertEqual((page['sha256'], page['offset']), (self.sha, cursor))
            chunks.append(page['text'])
            if page['next_offset'] is not None:
                self.assertGreater(page['next_offset'], cursor)
                self.assertEqual(page['next_offset'], cursor + len(page['text']))
            cursor = page['next_offset']
        self.assertEqual(''.join(chunks).encode(), self.target.read_bytes())
        missing = self.dispatch('payload', agent_id=self.child.name)
        self.assertFalse(json.loads(missing)['ok'])
        linked.change(self.target, result='changed reply')
        stale = json.loads(self.dispatch('payload', offset=1, **params))
        self.assertFalse(stale['ok'])
        self.assertNotIn('text', stale)
        self.assertIn('changed', stale['error'])

    def test_oversized_answer_never_looks_complete(self):
        answer = 'long answer' * 2000
        sha = linked.change(self.target, result=answer)
        view = json.loads(self.dispatch('poll', agent_id=self.child.name).partition(DIVIDER)[0])
        self.assertNotIn('result', view)
        self.assertEqual((view['result_sha256'], view['result_chars']), (sha, len(answer)))
        self.assertTrue(view['view_truncated'])
        self.assertIn('action=payload', view['detail'])
        for offset in (-1, 0.1, 999999):
            rejected = self.dispatch('payload', agent_id=self.child.name, result_sha256=sha, offset=offset)
            self.assertFalse(json.loads(rejected)['ok'])

    def test_descendant_only_even_with_correct_hash(self):
        sibling, _ = self.unit('agent-87654321')
        secret = linked.save(sibling / 'result.json', dict(status='done', result='other branch'))
        denied = self.dispatch('payload', agent_id=sibling.name, result_sha256=secret)
        self.assertIn('sibling', denied)
        self.assertNotIn('other branch', denied)
        args = dict(action='payload', agent_id=self.child.name, result_sha256=self.sha)
        self.assertIn('refused', forge_worker._dispatch({'task_id': self.tid}, 'delegate', args))
        self.assertIn('belong to the runtime', self.dispatch('payload', agent_id=self.child.name, _parent_request_path=''))
        self.assertFalse(json.loads(self.dispatch('payload', agent_id=self.child.name, kind='request',
                                 payload_sha256=hashlib.sha256((self.child / 'request.json').read_bytes()).hexdigest()))['ok'])

    def test_active_first_and_complete_scoped_roster_or_refused_cursor(self):
        parent = self.path.parent.name
        live, _ = self.unit('agent-00000001', parent_unit_id=parent, created='A', supervisor_pid=123)
        queued, _ = self.unit('agent-00000002', parent_unit_id=parent, created='A', status='queued')
        self.unit('agent-00000003', status='queued', brief='outside this branch')
        expected = {self.child.name, live.name, queued.name}
        for i in range(34):
            ended, _ = self.unit(f'agent-{i+100:08x}', created='B', brief='x' * 12000,
                                 parent_unit_id=parent if i else self.child.name)
            linked.save(ended / 'result.json', {'status': 'done'})
            expected.add(ended.name)
        with mock.patch.object(forge, '_pid_alive', return_value=True):
            first = page = json.loads(self.dispatch('list'))
            self.assertEqual((first['total'], first['nonterminal']), (len(expected), 2))
            self.assertEqual({r['id'] for r in page['rows'][:2]}, {live.name, queued.name})
            self.assertIsNotNone(first['next_offset'])
            ids = []
            while True:
                self.assertEqual(page['offset'], len(ids))
                ids.extend(r['id'] for r in page['rows'])
                if page['next_offset'] is None:
                    break
                output = self.dispatch('list', offset=page['next_offset'], list_sha256=first['list_sha256'])
                self.assertLessEqual(len(output), 4000)
                page = json.loads(output)
            self.assertCountEqual(ids, expected)
            self.unit('agent-00000004', status='queued', parent_unit_id=parent)
            stale = json.loads(self.dispatch('list', offset=first['next_offset'], list_sha256=first['list_sha256']))
            self.assertIn('restart', stale['error'])


class CoordinatorView(unittest.TestCase):
    setUp = linked.ReceiptTest.setUp

    def test_exact_reply_inside_preview_is_bound_but_not_full_presentation(self):
        import agent
        sha = linked.change(self.unit / 'result.json', trace=['long log' * 8000])
        linked.change(self.unit / 'checkpoint.json', result_sha256=sha)
        fact, matches = work_receipts.prepare_poll(self.base, linked.ROOT, linked.WORKER, 'coding_agent')
        self.assertTrue(fact['terminal'], fact)
        with mock.patch.object(forge, 'TASKS_DIR', self.tasks), mock.patch.object(forge, '_writer_ended', return_value=True):
            text = forge.agent(linked.ROOT, 'poll', agent_id=linked.WORKER)
            roster = json.loads(agent.tool_coding_agent(linked.ROOT, 'list', limit=1))
            self.assertEqual(roster['rows'][0]['id'], linked.WORKER)
            self.assertIn('error', json.loads(agent.tool_coding_agent(linked.ROOT, 'list', list_sha256='0'*64)))
            page = agent.tool_coding_agent(linked.ROOT, 'payload', agent_id=linked.WORKER,
                                           kind='result', result_sha256=sha)
            self.assertLessEqual(len(page), 4000)
            self.assertIsNotNone(json.loads(page)['next_offset'])
        body, _, logs = text.partition(DIVIDER)
        self.assertEqual(json.loads(body)['result'], 'Текст результата')
        self.assertFalse(matches(text))
        self.assertTrue(matches(text, preview=True))
        tampered = dict(json.loads(body), result='substituted')
        self.assertFalse(matches(json.dumps(tampered) + DIVIDER + logs, preview=True))
