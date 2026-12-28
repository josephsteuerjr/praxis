"""Task slots are lent to a branch, not freed or charged twice."""
import json
import sys
import unittest
from unittest import mock

import forge
import forge_capacity
import test_forge_coordination_2610 as fixture


class LoanedSlots(unittest.TestCase):
    patch = fixture.Coordination.patch
    unit = fixture.Coordination.unit

    def setUp(self):
        fixture.Coordination.setUp(self)
        self.patch('_QUEUE_OBSERVER', {})
        forge._save_task(dict(self.task, max_active_workers=2))
        self.memory_checks = []

        def measure(residents):
            self.memory_checks.append({r['id'] for r in residents})
            return ''

        self.enterContext(mock.patch.object(forge_capacity, 'launch_reason', measure))

    def lend(self, parent, child):
        forge._atomic_json(parent / 'handoff.json', dict(state='waiting', child_unit_id=child.name))

    def test_one_drain_admits_both_selected_children_and_no_siblings(self):
        a = self.unit('agent-aaaaaaaa', role='scout')
        b = self.unit('agent-bbbbbbbb', role='scout')
        # Sorted queue probes reservations before, between and after the loans.
        children = [self.unit('agent-' + str(i) * 8, role='scout', parent=parent.name, status='queued')
                    for i, parent in enumerate((a, a, b, b, a))]
        first, c, middle, d, last = children
        self.lend(a, c)
        self.lend(b, d)

        outcomes = forge.tick_queued(self.tid)
        self.assertEqual([row['agent_id'] for row in outcomes], [c.name, d.name])
        self.assertEqual([call.args[1].parent for call in self.spawn.call_args_list], [c, d])
        self.assertEqual(self.memory_checks, [{a.name, b.name}, {a.name, b.name, c.name}])
        for sibling in (first, middle, last):
            request = forge._read_json(sibling / 'request.json')
            self.assertEqual(request['status'], 'queued')
            self.assertIn('exhausted: 2/2', request['queued_reason'])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux supervisor group evidence')
    def test_reader_cannot_start_under_lost_parent_without_bound_handoff(self):
        parent = self.unit(role='scout')
        child = self.unit('agent-bbbbbbbb', role='scout', parent=parent.name, status='queued')
        self.patch('_pid_alive', lambda *args: False)
        self.assertTrue(forge._writer_ended(parent))
        forge.tick_queued(self.tid)
        self.spawn.assert_not_called()
        self.assertIn('exited', forge._read_json(child/'request.json')['queued_reason'])

    def test_unpublished_child_log_does_not_hold_a_loan(self):
        parent = self.unit(result={'status':'done'})
        child = self.unit('agent-bbbbbbbb', role='scout', parent=parent.name, status='queued')
        path = child/'request.json'
        (child/'supervisor.log').touch()
        self.assertFalse(forge._unstarted_descendant(self.tid, child.name, child))
        forge._atomic_json(path, dict(forge._read_json(path), status='starting', supervisor_publication_required=True))
        forge.tick_queued(self.tid)
        self.spawn.assert_not_called()
        self.assertTrue(forge._unstarted_descendant(self.tid, child.name, child))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux durable queue')
    def test_bad_wait_does_not_freeze_independent_scout(self):
        parent = self.unit(role='scout')
        child = self.unit('agent-bbbbbbbb', role='scout', parent=parent.name, result={'status':'done'})
        self.lend(parent, child)
        other = self.unit('agent-cccccccc', role='scout', status='queued')
        with mock.patch.object(forge, '_resume_child_wait', side_effect=ValueError('broken journal')):
            rows = forge.tick_queued(self.tid)
        self.assertTrue(any(r.get('status')=='unknown' and r['agent_id']==parent.name for r in rows), rows)
        self.assertTrue(any(r.get('pid') and r['agent_id']==other.name for r in rows), rows)

    def test_loan_to_reader_leaves_one_free_slot_but_no_free_writer(self):
        owner = self.unit()
        reader = self.unit('agent-bbbbbbbb', role='scout', parent=owner.name)
        self.lend(owner, reader)
        writer = self.unit('agent-cccccccc', status='queued')
        scout = self.unit('agent-dddddddd', role='scout', status='queued')

        outcome, = forge.tick_queued(self.tid)
        self.assertEqual(outcome['agent_id'], scout.name)
        self.assertIn('writer occupied: ' + owner.name, forge._read_json(writer / 'request.json')['queued_reason'])
        self.spawn.assert_called_once()

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux supervisor group evidence')
    def test_selected_writer_loss_requires_whole_branch_exit(self):
        parent = self.unit()
        child = self.unit('agent-bbbbbbbb', parent=parent.name)
        grandchild = self.unit('agent-cccccccc', parent=child.name)
        path = child / 'request.json'
        forge._atomic_json(path, dict(forge._read_json(path), supervisor_pid=782))
        self.patch('_pid_alive', lambda pid, *args: pid != 782)

        def held():
            handoff = dict(state='waiting', child_unit_id=child.name)
            with forge._mutation_lock(self.tid):
                reply = forge._child_wait_result(self.tid, child.name, child,
                    request=forge._read_json(parent / 'request.json'), handoff=handoff)
            self.assertFalse(reply and reply[1])
            self.assertNotIn('lost_child_request_sha256', handoff)
            self.assertFalse((parent / 'handoff.json').exists())

        self.assertEqual(forge._unit_state(child)['status'], 'lost')
        self.assertTrue(forge._writer_ended(child))
        held()  # live grandchild
        forge._atomic_json(grandchild / 'result.json', dict(status='done'))
        held()  # terminal but not released
        forge.release_worker_root(grandchild / 'request.json')
        with mock.patch.object(forge, '_group_live_members', return_value=None):
            held()  # dead supervisor, unproven process group
        job = self.directory / 'processes' / 'proc-aaaaaaaa'
        forge._atomic_json(job / 'request.json', dict(id=job.name, parent_unit_id=child.name,
                                                      supervisor_pid=781, supervisor_started_at='born'))
        held()  # detached writer
        forge._atomic_json(job / 'result.json', dict(status='done'))
        queued = self.unit('agent-dddddddd', parent=child.name, status='queued')
        with mock.patch.object(forge, 'tick_queued', side_effect=AssertionError('spin')):
            answer = json.loads(forge.agent(self.tid, 'wait', agent_id=child.name,
                                           _parent_request_path=str(parent / 'request.json')))
        self.assertEqual((answer['status'], answer['observation'], answer['blocked_descendant']),
                         ('blocked', 'missing_result', queued.name))
        self.assertFalse((child / 'result.json').exists())
        self.assertFalse(forge._yielded_to(self.tid, parent.name, child.name))
        self.assertEqual(forge._admission_reason(self.tid, str(parent / 'request.json'), general=True), '')
        self.spawn.assert_not_called()
