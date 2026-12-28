"""Wait/restart regressions at the worker wire and the locked queue, without processes."""
import json
import unittest
from unittest import mock

import forge
import forge_runtime
import forge_worker
import test_forge_delegate_results as views
import test_forge_loaned_slots as slots
import test_forge_mesh_worker as workers


class WaitJournal(unittest.TestCase):
    setUp = views.DelegateViews.setUp
    unit = views.DelegateViews.unit
    run_scripted = views.DelegateViews.run_scripted
    resume_wait = views.DelegateViews.resume_wait

    def interrupted(self, **args):
        call = workers.model_tools(('delegate', dict(action='wait', agent_id=self.child.name, **args)))
        self.enterContext(mock.patch.object(forge, '_durable_wait_eligible', return_value=True))
        with mock.patch.object(forge, '_child_wait_result', side_effect=workers.Interrupted), \
             self.assertRaises(workers.Interrupted):
            self.run_scripted(self.path, call)
        bound = forge._bound_child_wait(self.path.parent, forge._read_json(self.path))
        self.assertIsNotNone(bound)
        return bound

    def test_paging_defaults_survive_crash_and_exact_tool_input_is_preserved(self):
        self.interrupted(offset=0, kind='result', list_sha256=None, limit=8000)
        view = json.loads(self.resume_wait())
        self.assertEqual(view['result_sha256'], self.sha)
        trace, = forge._read_json(self.path.parent / 'result.json')['trace']
        self.assertEqual(trace['input'], dict(action='wait', agent_id=self.child.name,
                                              kind='result', offset=0, limit=8000))

    def claim_wait(self, *, launched=True):
        # Publish the launch ID like the real queue, without running a process.
        def publish(tid, directory, request, beat):
            views.linked.change(self.path, wait_launch_id=request['wait_launch_id'])
            return 123
        with mock.patch.object(forge, '_agent_capacity', return_value=''), \
             mock.patch.object(forge, '_launch_agent_unlocked', side_effect=publish) as spawn, \
             forge._mutation_lock(self.tid) as beat:
            pid = forge._resume_child_wait(self.tid, self.path.parent, forge._read_json(self.path), beat)
        self.assertEqual(pid, 123 if launched else None)
        self.assertEqual(spawn.call_count, int(launched))
        return forge._read_json(self.path.parent / 'resume.json')

    def continue_once(self):
        with mock.patch.object(forge_runtime, 'owns_wait_launch', return_value=True), \
             mock.patch.object(forge_worker, '_dispatch', side_effect=AssertionError('wait redispatched')):
            self.assertEqual(self.run_scripted(self.path, workers.finished), 0)
        events = forge_runtime.read_events(self.path.parent)['events']
        for kind in ('tool_dispatch', 'tool_result'):
            self.assertEqual(sum(event['kind'] == kind for event in events), 1)
        return self.seen[-1]['messages'][-1]['content'][0]['content']

    def test_interrupted_pressure_withdrawal_returns_the_queued_observation_once(self):
        import forge_capacity
        self.target.unlink()
        (self.child / 'supervisor.log').unlink()
        reason = forge_capacity.PRESSURE + 'low'
        views.linked.change(self.child / 'request.json', status='queued', queued_reason=reason)
        forge._save_task(dict(self.task, max_active_workers=1))
        def crash(_tid, kind, **fields):
            if kind == 'worker_wait_withdrawn':
                raise workers.Interrupted
        self.enterContext(mock.patch.object(forge, '_durable_wait_eligible', return_value=True))
        with mock.patch.object(forge, '_event', crash), mock.patch.object(forge, 'tick_queued',
                side_effect=AssertionError('unexpected tick')), self.assertRaises(workers.Interrupted):
            self.run_scripted(self.path, views.DelegateViews.wait_call(self))
        self.assertFalse(forge._yielded_to(self.tid, self.path.parent.name, self.child.name))
        views.linked.change(self.child / 'request.json', queued_reason='waiting for parent')
        receipt = self.claim_wait()
        self.assertNotIn('child_result_sha256', receipt)
        self.assertEqual(json.loads(self.continue_once()), dict(status='queued', reason=reason,
                         agent_id=self.child.name, observation='nonterminal'))
        self.assertFalse(self.target.exists())

    def test_replacement_crash_between_two_receipt_writes_is_recoverable(self):
        self.interrupted()
        first = self.claim_wait()
        save = forge_runtime.atomic_json
        def partial(path, value):
            save(path, value)
            if path.name in {'resume.json', 'handoff.json'}:
                raise workers.Interrupted
        with mock.patch.object(forge_runtime, 'atomic_json', partial), self.assertRaises(workers.Interrupted):
            self.claim_wait()
        replacement = self.claim_wait()
        self.assertNotEqual(first['wait_launch_id'], replacement['wait_launch_id'])
        self.assertEqual(first['wait_event_sha256'], replacement['wait_event_sha256'])
        self.assertEqual(json.loads(self.continue_once())['result_sha256'], self.sha)

    def test_selected_loss_wakes_cold_parent_only_after_proven_exit(self):
        self.target.unlink()
        self.interrupted()
        with mock.patch.object(forge, '_writer_ended', side_effect=lambda path: path != self.child):
            self.assertIsNone(self.claim_wait(launched=False))
        self.assertTrue(forge._yielded_to(self.tid, self.path.parent.name, self.child.name))
        receipt = self.claim_wait()
        self.assertNotIn('child_result_sha256', receipt)
        self.assertEqual(receipt['lost_child_request_sha256'], forge._result_identity(self.child / 'request.json'))
        view = json.loads(self.continue_once())
        self.assertEqual((view['status'], view['observation'], view['agent_id']),
                         ('blocked', 'missing_result', self.child.name))
        self.assertFalse({'result', 'result_sha256'} & view.keys())
        self.assertFalse(self.target.exists())
        self.assertNotIn('result_sha256', forge._read_json(self.path.parent / 'handoff.json'))
        events = forge_runtime.read_events(self.path.parent)['events']
        self.assertEqual([e['recovered_from'] for e in events if e['kind'] == 'tool_result'], ['forge_child_exit'])

    def test_unreadable_result_is_not_a_proven_missing_result(self):
        self.target.write_bytes(b'{')
        self.interrupted()
        self.claim_wait(launched=False)
        self.assertTrue(forge._yielded_to(self.tid, self.path.parent.name, self.child.name))
        self.assertEqual(self.target.read_bytes(), b'{')

    def test_logged_loss_survives_later_stop_without_claiming_its_result(self):
        self.target.unlink()
        event = forge_runtime.Journal.event
        def crash(journal, kind, **fields):
            row = event(journal, kind, **fields)
            if kind == 'tool_result':
                raise workers.Interrupted
            return row
        self.enterContext(mock.patch.object(forge, '_durable_wait_eligible', return_value=True))
        with mock.patch.object(forge, 'tick_queued', side_effect=AssertionError('spin')), \
             mock.patch.object(forge_runtime.Journal, 'event', crash), self.assertRaises(workers.Interrupted):
            self.run_scripted(self.path, views.DelegateViews.wait_call(self))
        directory = self.path.parent
        self.assertEqual(forge._read_json(directory / 'handoff.json')['state'], 'returned')
        logged = forge_runtime.read_events(directory)['events'][-1]
        output = forge_runtime.read_payload_full(directory, logged['output_ref'])
        sha = views.linked.save(self.target, dict(status='stopped'))
        stop = self.child / 'stop.json'
        views.linked.save(stop, dict(state='settled', result_sha256='0' * 64))
        self.claim_wait(launched=False)
        views.linked.change(stop, result_sha256=sha)
        self.claim_wait()
        self.assertEqual(self.continue_once(), output)
        self.assertEqual(json.loads(output)['observation'], 'missing_result')
        self.assertNotIn('result_sha256', json.loads(output))

    def test_loss_receipt_cannot_move_to_changed_child_request(self):
        self.target.unlink()
        self.interrupted()
        self.claim_wait()
        views.linked.change(self.child / 'request.json', supervisor_pid=513)
        with mock.patch.object(forge_runtime, 'owns_wait_launch', return_value=True):
            self.assertEqual(self.run_scripted(self.path, workers.finished), 2)
        self.assertIn('wait restart refused', forge._unit_state(self.path.parent)['liveness'])
        self.assertEqual(len(self.seen), 1)

    def test_admitted_route_refusal_stops_queue_restarts_for_exact_launch(self):
        views.linked.change(self.path, created='2026-12-16T00:01:00Z')
        self.interrupted()
        receipt = self.claim_wait()
        with mock.patch.object(forge_runtime, 'owns_wait_launch', return_value=True), \
             mock.patch.object(forge_worker, '_route_identity', return_value='other-route'):
            self.assertEqual(self.run_scripted(self.path, workers.finished), 2)
        self.assertIn('execution adapter/route changed', forge._unit_state(self.path.parent)['liveness'])
        for _ in range(2):
            self.assertEqual(self.claim_wait(launched=False), receipt)
        self.assertFalse((self.path.parent / 'result.json').exists())
        self.assertEqual(len(self.seen), 1)
        self.check_return(False)

    def check_return(self, expected):
        import work_exit, work_receipts
        target = work_receipts.lookup(self.base, self.tid, self.path.parent.name)
        self.assertTrue(target['verified'], target['reason'])
        self.assertEqual(work_receipts.recover(self.base, self.tid, self.path.parent.name)['reason'], 'missing_result')
        for pause in (False, True):
            self.assertEqual(work_exit.viable_wait(self.base, target, pause=pause), expected)

    def test_stale_refusal_does_not_block_recovery_of_crashed_replacement(self):
        views.linked.change(self.path, created='2026-12-16T00:01:00Z')
        self.interrupted()
        first = self.claim_wait()
        views.linked.save(self.path.parent / 'wait-restart-refused.json', dict(wait_launch_id='earlier'))
        self.check_return(True)
        second = self.claim_wait()
        self.assertNotEqual(first['wait_launch_id'], second['wait_launch_id'])
        self.assertEqual(first['wait_event_sha256'], second['wait_event_sha256'])
        self.assertEqual(json.loads(self.continue_once())['result_sha256'], self.sha)

    def test_different_journal_input_cannot_settle_even_if_same_child(self):
        _, state, binding = self.interrupted(offset=0)
        directory = self.path.parent
        journal = forge_runtime.Journal(directory)
        self.addCleanup(journal.close)
        events = list(forge_runtime._wait_events(directory, state, binding))
        events[0]['input_ref'] = journal.payload(json.dumps(dict(action='wait', agent_id=self.child.name,
                                                                offset=False), sort_keys=True))
        with mock.patch.object(forge_runtime, '_wait_events', return_value=events):
            self.assertFalse(forge_runtime.settle_wait(journal, state, binding, 'unexpected', self.child.name))

    def test_no_silent_fallback_to_unbound_slot_loan(self):
        with mock.patch.object(forge, '_durable_wait_eligible', return_value=True), \
             mock.patch.object(forge_runtime, 'wait_checkpoint', return_value=None):
            self.assertEqual(self.run_scripted(self.path, views.DelegateViews.wait_call(self), workers.finished), 0)
        self.assertFalse((self.path.parent / 'handoff.json').exists())
        self.assertEqual(json.loads(self.seen[-1]['messages'][-1]['content'][0]['content'])['status'], 'refused')

    def check_recoverable_error(self, fault, handoff_state):
        directory = self.path.parent
        with mock.patch.object(forge, '_durable_wait_eligible', return_value=True):
            with fault:
                self.assertEqual(self.run_scripted(self.path, views.DelegateViews.wait_call(self)), 2)
            self.assertEqual(len(self.seen), 1)
            self.assertFalse((directory / 'result.json').exists())
            bound = forge._bound_child_wait(directory, forge._read_json(self.path))
            self.assertEqual(bound[0]['state'], handoff_state)
            self.assertFalse(any(event['kind'] == 'tool_result'
                                 for event in forge_runtime.read_events(directory)['events']))
            self.assertEqual(json.loads(self.resume_wait())['result_sha256'], self.sha)

    def test_event_failure_after_handoff_preserves_wait_instead_of_tool_error(self):
        def fail(_tid, kind, **_fields):
            if kind == 'worker_yielded':
                raise OSError('task log unavailable')
        self.check_recoverable_error(mock.patch.object(forge, '_event', fail), 'waiting')

    def test_result_write_failure_after_reacquisition_preserves_wait(self):
        event = forge_runtime.Journal.event
        def fail(journal, kind, **fields):
            if kind == 'tool_result':
                raise OSError('journal temporarily unavailable')
            return event(journal, kind, **fields)
        self.check_recoverable_error(mock.patch.object(forge_runtime.Journal, 'event', fail), 'returned')

    def test_failure_before_handoff_is_still_an_ordinary_tool_error(self):
        with mock.patch.object(forge, '_durable_wait_eligible', return_value=True), \
             mock.patch.object(forge, '_save_worker_handoff', side_effect=OSError('not saved')):
            self.assertEqual(self.run_scripted(self.path, views.DelegateViews.wait_call(self), workers.finished), 0)
        trace, = forge._read_json(self.path.parent / 'result.json')['trace']
        self.assertIn('Tool error OSError: not saved', trace['output'])

    def test_worker_keeps_one_durable_intent_during_unresolved_stop(self):
        stop = self.child / 'stop.json'
        forge._atomic_json(stop, dict(state='unresolved'))
        def settle(_):
            self.assertEqual(tick.call_count, 1)
            self.assertTrue(forge._bound_child_wait(self.path.parent, forge._read_json(self.path)))
            self.assertFalse(any(row['kind'] == 'tool_result'
                                 for row in forge_runtime.read_events(self.path.parent)['events']))
            forge._atomic_json(stop, dict(state='settled', result_sha256=self.sha))
        with mock.patch.object(forge, '_durable_wait_eligible', return_value=True), \
             mock.patch.object(forge, 'tick_queued', side_effect=settle) as tick:
            self.assertEqual(self.run_scripted(self.path, views.DelegateViews.wait_call(self), workers.finished), 0)
        tick.assert_called_once()
        trace, = forge._read_json(self.path.parent / 'result.json')['trace']
        self.assertEqual(json.loads(trace['output'])['status'], 'settled')

    def summary(self, answer, *calls):
        views.linked.change(self.path, max_iters=1)
        self.sha = views.linked.change(self.target, result=answer)
        self.assertEqual(self.run_scripted(self.path, workers.model_tools(*[
            ('delegate', dict(action=action, agent_id=self.child.name, result_sha256=self.sha))
            for action in calls]), workers.finished), 0)
        _, summary = self.seen
        self.assertIsNone(summary['tools'])
        result = forge._read_json(self.path.parent / 'result.json')
        self.assertEqual(result['status'], 'stalled')  # no new turn or claim of completion
        self.assertEqual(result['iters_used'], 1)
        for item, logged in zip(summary['messages'][-2]['content'], result['trace']):
            self.assertEqual(item['content'], logged['output'])
            self.assertLessEqual(len(logged['output']), 12000)
        extra = summary['messages'][-1]['content']
        self.assertLessEqual(len(extra), 32000)
        return extra, result

    def test_last_turn_quotes_exact_answer_once_without_nested_trace(self):
        answer = 'ответ🙂\r\n' * 2000
        extra, result = self.summary(answer, 'wait', 'poll')
        line, = extra.splitlines()[2:]
        self.assertEqual(json.loads(line), dict(agent_id=self.child.name, result_sha256=self.sha, result=answer))
        self.assertNotIn('unread_child_answers', result)

    def test_summary_overflow_leaves_coordinator_a_working_page_call(self):
        extra, result = self.summary('x' * 50000, 'wait')
        self.assertIn('still omitted: 1', extra)
        address, = result['unread_child_answers']['records']
        page = json.loads(forge.agent(**address['arguments']))
        self.assertEqual(page['sha256'], self.sha)
        self.assertGreater(page['next_offset'], 0)

    def test_final_partial_payload_page_does_not_hide_answer(self):
        answer = 'child evidence ' * 1000
        extra, _ = self.summary(answer, 'payload')
        self.assertEqual(json.loads(extra.splitlines()[-1])['result'], answer)

    def test_summary_answer_requires_current_hash_and_ancestry(self):
        args = self.tid, str(self.path), self.child.name, self.sha
        views.linked.change(self.child / 'request.json', parent_unit_id='')
        with self.assertRaisesRegex(ValueError, 'descendant'):
            forge.delegate_answer(*args)
        views.linked.change(self.child / 'request.json', parent_unit_id=self.path.parent.name)
        views.linked.change(self.target, result='other answer')
        with self.assertRaisesRegex(ValueError, 'changed'):
            forge.delegate_answer(*args)


class WaitQueue(unittest.TestCase):
    setUp = slots.LoanedSlots.setUp
    patch = slots.LoanedSlots.patch
    unit = slots.LoanedSlots.unit
    lend = slots.LoanedSlots.lend

    def pair(self):
        self.patch('emit_unit_event', mock.Mock())
        parent = self.unit()
        return parent, self.unit('agent-bbbbbbbb', parent=parent.name, role='scout', status='queued')

    def test_definite_spawn_failure_releases_slot_and_survives_stop(self):
        parent, child = self.pair()
        self.spawn.side_effect = OSError('synthetic spawn error')
        tick = forge.tick_queued
        def once(tid):
            self.assertFalse(self.spawn.called, 'spin after failed launch')
            return tick(tid)
        with mock.patch.object(forge, 'tick_queued', side_effect=once):
            reply = json.loads(forge.agent(self.tid, 'wait', agent_id=child.name,
                                           _parent_request_path=str(parent / 'request.json')))
        self.assertEqual((reply['status'], reply['result']['status']), ('settled', 'error'))
        self.assertIn('synthetic spawn error', reply['result']['error'])
        self.assertTrue(forge._writer_ended(child))
        self.assertEqual(forge.control(self.tid, 'stop', child.name)['status'], 'settled')
        self.assertEqual(forge._result_identity(child / 'result.json'), reply['result_sha256'])
        views.linked.change(child / 'request.json', brief='different assignment')
        self.assertFalse(forge._writer_ended(child))
        self.assertFalse(forge._root_released(self.tid, child.name))

    def test_error_without_launch_receipt_is_not_proof(self):
        parent, child = self.pair()
        views.linked.change(child / 'request.json', status='starting', supervisor_publication_required=True)
        forge._atomic_json(child / 'result.json', dict(status='error', reported_inline=True))
        self.assertFalse(forge._writer_ended(child))
        self.assertIsNone(forge._child_wait_result(self.tid, child.name, child,
            request=forge._read_json(parent / 'request.json'), handoff={}))

    def test_failure_after_process_creation_never_releases_the_slot(self):
        parent, child = self.pair()
        self.lend(parent, child)
        self.spawn.side_effect = forge._RunnerStartedBeforeError(781, OSError('log close'))
        def birth(pid):
            if self.spawn.called and pid == 781:
                raise OSError('publication failed')
            return 'born'
        with mock.patch.object(forge, '_proc_started_at', side_effect=birth):
            outcome, = forge.tick_queued(self.tid)
        self.spawn.assert_called_once()
        self.assertEqual(outcome['status'], 'unknown')
        self.assertFalse((child / 'result.json').exists())
        self.assertFalse(forge._writer_ended(child))
        self.assertTrue(forge._yielded_to(self.tid, parent.name, child.name))

    def test_selected_stop_fence_during_wait_returns_only_after_settlement(self):
        parent, child = self.pair()
        states = iter(['pending', 'settle'])
        def stop(tid):
            self.assertTrue(forge._yielded_to(tid, parent.name, child.name))
            if next(states) == 'pending':
                forge._atomic_json(child / 'stop.json', dict(state='pending'))
            else:
                self.assertEqual(forge.control(tid, 'stop', child.name)['status'], 'settled')
        with mock.patch.object(forge, 'tick_queued', side_effect=stop):
            reply = json.loads(forge.agent(self.tid, 'wait', agent_id=child.name,
                                           _parent_request_path=str(parent / 'request.json')))
        self.assertEqual(reply['result']['status'], 'stopped')
        self.assertEqual(forge._admission_reason(self.tid, str(parent / 'request.json')), '')
        self.spawn.assert_not_called()

    def test_resumed_never_started_grandchild_is_a_blocker_not_a_live_writer(self):
        parent = self.unit()
        child = self.unit('agent-bbbbbbbb', parent=parent.name, role='scout')
        grandchild = self.unit('agent-cccccccc', parent=child.name, role='scout', status='queued')
        self.assertEqual(forge.control(self.tid, 'stop', grandchild.name)['status'], 'settled')
        successor = forge.control(self.tid, 'resume', grandchild.name)['agent_id']
        queued = child.parent / successor
        forge._atomic_json(child / 'result.json', dict(status='stalled'))
        forge.release_worker_root(child / 'request.json')
        with mock.patch.object(forge, 'tick_queued', side_effect=AssertionError('spin')):
            reply = json.loads(forge.agent(self.tid, 'wait', agent_id=child.name,
                                           _parent_request_path=str(parent / 'request.json')))
        self.assertEqual((reply['status'], reply['blocked_descendant']), ('blocked', successor))
        self.assertEqual(forge._unit_state(queued)['status'], 'queued')
        views.linked.change(grandchild / 'result.json', note='changed')
        self.assertFalse(forge._unstarted_descendant(self.tid, successor, queued))
        self.spawn.assert_not_called()

    def checkpoint_resume(self, *, lost=False, inherited=False, early_stop=False):
        parent = self.unit()
        child = self.unit('agent-bbbbbbbb', parent=parent.name, role='scout')
        source = self.unit('agent-cccccccc', parent=child.name, role='scout')
        journal = forge_runtime.Journal(source)
        try:
            journal.start(forge._read_json(source / 'request.json'), dict(next_boundary='model_ready'))
        finally:
            journal.close()
        if not lost:
            forge._atomic_json(source / 'result.json', dict(status='error'))
        else:
            views.linked.change(source / 'request.json', supervisor_pid=782)
            self.patch('_pid_alive', lambda pid, *args: pid != 782)
        ended = forge._writer_ended
        self.patch('_writer_ended', lambda directory: directory == source or ended(directory))
        successor = forge.control(self.tid, 'resume', source.name)['agent_id']
        if inherited:
            self.assertEqual(forge.control(self.tid, 'stop', successor)['status'], 'settled')
            successor = forge.control(self.tid, 'resume', successor)['agent_id']
        queued = child.parent / successor
        receipt = (queued / 'resume.json').read_bytes()
        if early_stop:
            self.assertEqual(forge.control(self.tid, 'stop', successor)['status'], 'settled')
        forge._atomic_json(child / 'result.json', dict(status='stalled'))
        forge.release_worker_root(child / 'request.json')
        with mock.patch.object(forge, 'tick_queued', side_effect=AssertionError('spin')):
            reply = json.loads(forge.agent(self.tid, 'wait', agent_id=child.name,
                                           _parent_request_path=str(parent / 'request.json')))
        expected = source.name if early_stop else successor
        self.assertEqual((reply['status'], reply['blocked_descendant']), ('blocked', expected))
        if early_stop:
            self.assertEqual(reply['observation'], 'missing_result')
        else:
            self.assertEqual((queued / 'resume.json').read_bytes(), receipt)
            self.assertEqual(forge._unit_state(queued)['status'], 'queued')
        self.spawn.assert_not_called()
        if lost:
            if not early_stop:
                self.assertEqual(forge.control(self.tid, 'stop', successor)['status'], 'settled')
            with forge._mutation_lock(self.tid):
                recovered, _ = forge._child_wait_result(self.tid, child.name, child,
                    request=forge._read_json(parent / 'request.json'),
                    handoff=forge._read_json(parent / 'handoff.json'))
            self.assertEqual(json.loads(recovered), reply)
        return queued

    def test_checkpoint_resume_is_blocked_only_with_intact_pending_evidence(self):
        queued = self.checkpoint_resume()
        views.linked.change(queued / 'resume.json', authorized=False)
        self.assertFalse(forge._unstarted_descendant(self.tid, queued.name, queued))
        views.linked.change(queued / 'resume.json', authorized=True, checkpoint_sha256='0' * 64)
        self.assertFalse(forge._unstarted_descendant(self.tid, queued.name, queued))

    def test_checkpoint_resume_after_stopped_replacement_is_also_blocked(self):
        queued = self.checkpoint_resume(inherited=True)
        (queued / 'resume.json').rename(queued / 'resume-consumed-old.json')
        self.assertFalse(forge._unstarted_descendant(self.tid, queued.name, queued))

    def test_checkpoint_resume_of_proven_extinct_writer_without_result_is_blocked(self):
        self.checkpoint_resume(lost=True)

    def test_successor_stopped_before_first_wait(self):
        self.checkpoint_resume(lost=True, early_stop=True)
